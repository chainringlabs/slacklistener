"""Bounded HTTP fetches for untrusted remote content."""

import time
import zlib
from typing import Any, Dict, Optional

import requests
from urllib3.exceptions import ProtocolError, ReadTimeoutError
from urllib3.exceptions import SSLError as Urllib3SSLError

_CHUNK_SIZE = 64 * 1024

# The encodings this module can decode under its own size limit. Asking for
# only these keeps servers from sending one (zstd, br) that it would refuse.
_ACCEPT_ENCODING = "gzip, deflate"


def _now() -> float:
    """Monotonic clock (a function of its own so tests can control it)."""
    return time.monotonic()


class ResponseTooLarge(Exception):
    """The response body is larger than the caller's limit."""


class FetchDeadlineExceeded(Exception):
    """The response did not finish within the caller's total deadline."""


class UnsupportedContentEncoding(Exception):
    """The response uses a Content-Encoding this module does not decode."""


def _decoder_for(content_encoding: str) -> Optional[Any]:
    """Return a zlib decompressor for a Content-Encoding, or None for identity."""
    encoding = content_encoding.strip().lower()
    if encoding in ("", "identity"):
        return None
    if encoding in ("gzip", "x-gzip"):
        return zlib.decompressobj(16 + zlib.MAX_WBITS)
    if encoding == "deflate":
        return zlib.decompressobj(zlib.MAX_WBITS)
    raise UnsupportedContentEncoding()


def fetch_limited(
    url: str,
    *,
    timeout: float,
    max_bytes: int,
    deadline: Optional[float] = None,
    headers: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
) -> bytes:
    """
    GET a URL and return its body, refusing bodies over a size limit.

    Unlike a plain ``requests.get``, the body is streamed and the read stops as
    soon as it passes ``max_bytes`` (counted both as received and after gzip or
    deflate decoding, so a compressed response cannot expand past the limit),
    and the body must finish arriving within ``deadline`` seconds of the start
    (``timeout`` alone bounds each read, not the total). The deadline is checked
    after each socket read of the body; the connect and the response headers
    are bounded only by ``timeout`` per read.

    Args:
        url: URL to fetch
        timeout: Connect and per-read timeout in seconds
        max_bytes: Largest body to accept
        deadline: Total time allowed in seconds; defaults to ``timeout``
        headers: Request headers
        params: Query parameters

    Returns:
        The response body

    Raises:
        requests.RequestException: On connection errors and non-2xx statuses
        ResponseTooLarge: If the body is larger than ``max_bytes``
        FetchDeadlineExceeded: If the transfer takes longer than ``deadline``
        UnsupportedContentEncoding: If the body uses another Content-Encoding
    """
    limit = deadline if deadline is not None else timeout
    start = _now()
    request_headers = {**(headers or {}), "Accept-Encoding": _ACCEPT_ENCODING}

    with requests.get(
        url, headers=request_headers, params=params, timeout=timeout, stream=True
    ) as response:
        response.raise_for_status()

        declared = response.headers.get("Content-Length", "")
        if declared.isdigit() and int(declared) > max_bytes:
            raise ResponseTooLarge()

        decoder = _decoder_for(response.headers.get("Content-Encoding", ""))
        try:
            return _read_body(response.raw, decoder, start, limit, max_bytes)
        except ReadTimeoutError as e:
            raise requests.ConnectionError() from e
        except ProtocolError as e:
            raise requests.exceptions.ChunkedEncodingError() from e
        except Urllib3SSLError as e:
            raise requests.exceptions.SSLError() from e
        except zlib.error as e:
            raise requests.exceptions.ContentDecodingError() from e


def _read_body(
    raw: Any, decoder: Optional[Any], start: float, limit: float, max_bytes: int
) -> bytes:
    """
    Read a response body under a total deadline and a decoded size limit.

    ``read1`` makes at most one socket read per call, so the deadline is checked
    after every receive: a server that sends one byte inside each per-read
    timeout still stops at the deadline. The body is read without urllib3's
    decoding, whose ``read1`` keeps reading while the decoder yields nothing
    (a gzip stream of empty blocks), and decoded here instead.
    """
    chunks = []
    received = 0
    total = 0
    while True:
        data = raw.read1(_CHUNK_SIZE, decode_content=False)
        if _now() - start > limit:
            raise FetchDeadlineExceeded()
        if not data:
            break
        received += len(data)
        if received > max_bytes:
            raise ResponseTooLarge()
        if decoder is not None:
            # Ask for one byte past the limit, so going over it is detectable.
            data = decoder.decompress(data, max_bytes - total + 1)
        total += len(data)
        if total > max_bytes:
            raise ResponseTooLarge()
        chunks.append(data)

    if decoder is not None:
        tail = decoder.flush()
        if total + len(tail) > max_bytes:
            raise ResponseTooLarge()
        chunks.append(tail)

    return b"".join(chunks)


def safe_error_summary(exc: BaseException) -> str:
    """
    Describe a fetch error without its message.

    The message of a ``requests`` exception holds the request URL, query string
    included, which can carry an API key. This returns only the exception type
    and, for an HTTP error, the status code.

    Args:
        exc: The exception to describe

    Returns:
        A string that is safe to log or show
    """
    name = type(exc).__name__
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        return f"{name} (HTTP {exc.response.status_code})"
    return name
