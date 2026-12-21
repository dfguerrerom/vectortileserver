import re
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Optional

from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)

from vectortileserver.logger import logger

if TYPE_CHECKING:
    from vectortileserver.server import TileServer


def _file_iterator(path: Path, start: int, length: int, chunk_size: int = 8192) -> Iterator[bytes]:
    """
    Stream file content in chunks.

    Args:
        path: Path to the file
        start: Starting byte position
        length: Number of bytes to read
        chunk_size: Size of chunks to read

    Yields:
        Chunks of file data
    """
    with open(path, "rb") as f:
        f.seek(start)
        bytes_read = 0
        while bytes_read < length:
            chunk = f.read(min(chunk_size, length - bytes_read))
            if not chunk:
                break
            bytes_read += len(chunk)
            yield chunk


# The endpoint serves whatever `filePath` names inside an allowed directory, and
# callers mount it on public origins. Serving only archives means containment is
# enough to reason about.
_ALLOWED_SUFFIXES = frozenset({".pmtiles"})

# A ranges-specifier is `unit=range-set`, and unit names are case-insensitive
# (RFC 9110 §14.1).
_RANGES_SPECIFIER_RE = re.compile(r"([!#$%&'*+.^_`|~0-9A-Za-z-]+)=(.*)")

# The first byte range-spec: `first-last`, `first-` or the suffix form `-N`
# (RFC 9110 §14.1.2). A multi-range request is answered with its first range
# only, which a 206 may do (§15.3.7).
_FIRST_BYTE_RANGE_RE = re.compile(r"(\d*)-(\d*)(?:[ \t]*,.*)?")


def _validate_file_path(file_path: Path, tile_server_instance: "TileServer") -> Optional[str]:
    """
    Validate that a file path is within allowed directories.

    Args:
        file_path: Path to validate

    Returns:
        Error message if validation fails, None if valid
    """
    if file_path.suffix.lower() not in _ALLOWED_SUFFIXES:
        return "Access denied: only .pmtiles files are served"

    try:
        resolved_path = file_path.resolve()
        for allowed_dir in tile_server_instance.config.allowed_directories:
            try:
                resolved_path.relative_to(allowed_dir)
                return None
            except ValueError:
                continue

        return "Access denied: File path is outside allowed directories"
    except Exception as e:
        return f"Invalid file path: {e!s}"


async def pmtiles_endpoint(request: Request, tile_server_instance: "TileServer") -> Response:
    """
    Serve a byte-range of the requested PMTiles file.
    The client must specify the filename in the URL.
    """
    logger.debug("Serving PMTiles file from endpoint")
    file_path_str = request.query_params.get("filePath")
    if not file_path_str:
        return PlainTextResponse("Filename not specified", status_code=400)

    file_path = Path(file_path_str)
    validation_error = _validate_file_path(file_path, tile_server_instance)
    if validation_error:
        return PlainTextResponse(validation_error, status_code=403)

    if not file_path.exists():
        return PlainTextResponse("PMTiles file not found", status_code=404)

    file_size = file_path.stat().st_size
    range_header = request.headers.get("range")

    if range_header is None:
        return FileResponse(
            path=str(file_path),
            media_type="application/octet-stream",
            filename=str(file_path.name),
        )

    specifier = _RANGES_SPECIFIER_RE.fullmatch(range_header)
    if specifier is None:
        return PlainTextResponse("Invalid Range header", status_code=400)

    unit, range_set = specifier.groups()
    if unit.lower() != "bytes":
        # RFC 9110 §14.2: an origin server MUST ignore a unit it doesn't know.
        # Not FileResponse: recent Starlette applies Range there itself and
        # answers other units with 400.
        return StreamingResponse(
            _file_iterator(file_path, 0, file_size),
            headers={"Accept-Ranges": "bytes", "Content-Length": str(file_size)},
            media_type="application/octet-stream",
        )

    range_match = _FIRST_BYTE_RANGE_RE.fullmatch(range_set)
    first, last = range_match.groups() if range_match else ("", "")
    if not first and not last:
        return PlainTextResponse("Invalid Range header", status_code=400)
    if first and last and int(last) < int(first):
        return PlainTextResponse("Invalid Range header", status_code=400)

    if first:
        start = int(first)
        end = min(int(last), file_size - 1) if last else file_size - 1
    else:
        # A suffix range (`bytes=-N`) asks for the last N bytes. `bytes=-0`
        # lands on start == file_size, which RFC 9110 makes unsatisfiable.
        start = max(file_size - int(last), 0)
        end = file_size - 1

    logger.debug(f"Range request: {start}-{end}")

    if start >= file_size:
        return PlainTextResponse(
            "Requested Range Not Satisfiable",
            status_code=416,
            headers={"Content-Range": f"bytes */{file_size}"},
        )

    length = end - start + 1

    headers = {
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
    }

    # Use streaming response for better memory management
    return StreamingResponse(
        _file_iterator(file_path, start, length),
        status_code=206,
        headers=headers,
        media_type="application/octet-stream",
    )
