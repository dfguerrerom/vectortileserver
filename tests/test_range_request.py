"""
HTTP range-request behavior of the local tile server.

PMTiles readers fetch archives in byte ranges, so `206` plus a correct
`Content-Range` is the contract everything else rests on. Runs against a
synthetic archive by default; set VECTORTILESERVER_TEST_PMTILES to a real file
to exercise that one instead:

    VECTORTILESERVER_TEST_PMTILES=~/data/some.pmtiles pytest tests/test_range_request.py
"""

import os
from pathlib import Path

import httpx
import pytest

from vectortileserver.client import TileClient


@pytest.fixture
def data_source(pmtiles_file):
    override = os.environ.get("VECTORTILESERVER_TEST_PMTILES", "")
    if override and Path(override).expanduser().is_file():
        return Path(override).expanduser()
    return pmtiles_file


@pytest.fixture
def tile_url(data_source):
    client = TileClient(data_source, allowed_directories=[data_source.parent])
    return client.pmtiles_url


def test_a_range_request_returns_partial_content(tile_url):
    response = httpx.get(tile_url, headers={"range": "bytes=0-127"})

    assert response.status_code == 206
    assert response.headers["content-range"].startswith("bytes 0-127/")
    assert response.headers["accept-ranges"] == "bytes"
    assert len(response.content) == 128


def test_a_request_without_a_range_returns_the_whole_file(tile_url, data_source):
    response = httpx.get(tile_url)

    assert response.status_code == 200
    assert len(response.content) == data_source.stat().st_size


def test_a_range_starting_past_the_end_is_not_satisfiable(tile_url, data_source):
    beyond = data_source.stat().st_size + 10

    response = httpx.get(tile_url, headers={"range": f"bytes={beyond}-"})

    assert response.status_code == 416


def test_a_416_tells_the_client_the_complete_length(tile_url, data_source):
    size = data_source.stat().st_size

    response = httpx.get(tile_url, headers={"range": f"bytes={size}-"})

    assert response.status_code == 416
    assert response.headers["content-range"] == f"bytes */{size}"


def test_a_suffix_range_returns_the_last_bytes(tile_url, data_source):
    data = data_source.read_bytes()
    size = len(data)

    response = httpx.get(tile_url, headers={"range": "bytes=-16"})

    assert response.status_code == 206
    assert response.headers["content-range"] == f"bytes {size - 16}-{size - 1}/{size}"
    assert response.content == data[-16:]


def test_a_suffix_longer_than_the_file_returns_all_of_it(tile_url, data_source):
    data = data_source.read_bytes()
    size = len(data)

    response = httpx.get(tile_url, headers={"range": f"bytes=-{size + 100}"})

    assert response.status_code == 206
    assert response.headers["content-range"] == f"bytes 0-{size - 1}/{size}"
    assert response.content == data


def test_an_empty_suffix_is_not_satisfiable(tile_url, data_source):
    size = data_source.stat().st_size

    response = httpx.get(tile_url, headers={"range": "bytes=-0"})

    assert response.status_code == 416
    assert response.headers["content-range"] == f"bytes */{size}"


def test_a_range_ending_before_it_starts_is_rejected(tile_url):
    response = httpx.get(tile_url, headers={"range": "bytes=10-5"})

    assert response.status_code == 400


@pytest.mark.parametrize("range_header", ["bytes=0-10x", "bytes = 0-10"])
def test_a_malformed_range_is_rejected(tile_url, range_header):
    response = httpx.get(tile_url, headers={"range": range_header})

    assert response.status_code == 400


def test_the_range_unit_is_case_insensitive(tile_url, data_source):
    size = data_source.stat().st_size

    response = httpx.get(tile_url, headers={"range": "Bytes=0-10"})

    assert response.status_code == 206
    assert response.headers["content-range"] == f"bytes 0-10/{size}"


def test_a_range_in_an_unknown_unit_is_ignored(tile_url, data_source):
    """RFC 9110 §14.2: an origin server MUST ignore a range unit it doesn't understand."""
    response = httpx.get(tile_url, headers={"range": "items=0-5"})

    assert response.status_code == 200
    assert "content-range" not in response.headers
    assert response.headers["accept-ranges"] == "bytes"
    assert response.content == data_source.read_bytes()


@pytest.mark.parametrize("range_header", ["bytes=0-10,20-30", "bytes=0-10, 20-30"])
def test_a_multi_range_request_gets_its_first_range(tile_url, data_source, range_header):
    """RFC 9110 §15.3.7 lets a 206 carry a subset of the requested ranges."""
    data = data_source.read_bytes()

    response = httpx.get(tile_url, headers={"range": range_header})

    assert response.status_code == 206
    assert response.headers["content-range"] == f"bytes 0-10/{len(data)}"
    assert response.content == data[:11]


def test_a_path_outside_the_allowed_directories_is_refused(tile_url):
    response = httpx.get(tile_url.split("?")[0], params={"filePath": "/etc/passwd"})

    assert response.status_code == 403


def test_there_is_no_shutdown_route(tile_url):
    """
    An unauthenticated kill switch on a loopback port is reachable from any page
    the user happens to have open. It had no callers; keep it that way.
    """
    base = tile_url.split("/pmtiles")[0]

    assert httpx.get(f"{base}/shutdown").status_code == 404
