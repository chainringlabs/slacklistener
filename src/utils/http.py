"""Bounded HTTP fetches for untrusted remote content."""

import time
import zlib
from typing import Any, Dict, Mapping, NamedTuple, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import requests
from urllib3.exceptions import ProtocolError, ReadTimeoutError
from urllib3.exceptions import SSLError as Urllib3SSLError

_CHUNK_SIZE = 64 * 1024

# The encodings this module can decode under its own size limit. Asking for
# only these keeps servers from sending one (zstd, br) that it would refuse.
_ACCEPT_ENCODING = "gzip, deflate"

_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

# Headers that carry a credential: kept only while redirects stay on the origin.
_CREDENTIAL_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})


def _now() -> float:
    """Monotonic clock (a function of its own so tests can control it)."""
    return time.monotonic()


class ResponseTooLarge(Exception):
    """The response body is larger than the caller's limit."""


class FetchDeadlineExceeded(Exception):
    """The response did not finish within the caller's total deadline."""


class UnsupportedContentEncoding(Exception):
    """The response uses a Content-Encoding this module does not decode."""


class _BodyDecoder:
    """
    Decode a gzip or deflate body, with the output of each call bounded.

    A gzip body may hold several members, decoded in turn. A body that ends
    before its compressed stream does, or deflate data followed by more bytes,
    raises ``zlib.error``.
    """

    def __init__(self, gzip_format: bool):
        self._gzip = gzip_format
        self._wbits = 16 + zlib.MAX_WBITS if gzip_format else zlib.MAX_WBITS
        self._obj = zlib.decompressobj(self._wbits)
        self._fed = False

    def decompress(self, data: bytes, room: int) -> bytes:
        """Decode ``data``, returning at most ``room`` bytes (``room`` >= 1)."""
        out = bytearray()
        while data and len(out) < room:
            if self._obj.eof:
                if not self._gzip:
                    raise zlib.error("data after the end of the deflate stream")
                self._obj = zlib.decompressobj(self._wbits)
            self._fed = True
            out += self._obj.decompress(data, room - len(out))
            data = self._obj.unused_data if self._obj.eof else b""
        return bytes(out)

    def finish(self) -> bytes:
        """Return the last output; raise if the compressed stream is incomplete."""
        if not self._fed:
            return b""
        tail = self._obj.flush()
        if not self._obj.eof:
            raise zlib.error("compressed body ended before its end marker")
        return tail


def _decoder_for(content_encoding: str) -> Optional[_BodyDecoder]:
    """Return a decoder for a Content-Encoding, or None for identity."""
    encoding = content_encoding.strip().lower()
    if encoding in ("", "identity"):
        return None
    if encoding in ("gzip", "x-gzip"):
        return _BodyDecoder(gzip_format=True)
    if encoding == "deflate":
        return _BodyDecoder(gzip_format=False)
    raise UnsupportedContentEncoding()


def _origin(url: str) -> Tuple[str, Optional[str], Optional[int]]:
    """Return the scheme, host, and effective port of a URL."""
    parts = urlsplit(url)
    default_port = {"http": 80, "https": 443}.get(parts.scheme)
    try:
        port = parts.port or default_port
    except ValueError:
        port = None
    return parts.scheme, parts.hostname, port


def _send(
    session: requests.Session,
    url: str,
    headers: Dict[str, str],
    params: Optional[Dict[str, Any]],
    timeout: float,
) -> requests.Response:
    """
    Send one GET, streamed, and return its response without following redirects.

    ``Session.send`` reads the whole body of a redirect response, with no limit,
    even when ``allow_redirects`` is False (to fill in ``Response.next``). The
    transport adapter does not, so the request goes to it directly, with the
    proxy, TLS, and netrc settings that ``Session.request`` would use.
    """
    prepared = session.prepare_request(
        requests.Request("GET", url, headers=headers, params=params)
    )
    settings = session.merge_environment_settings(prepared.url, {}, True, None, None)
    return session.get_adapter(prepared.url).send(
        prepared,
        stream=True,
        timeout=timeout,
        verify=settings["verify"],
        proxies=settings["proxies"],
        cert=settings["cert"],
    )


class FetchedResponse(NamedTuple):
    """A bounded fetch's body, with the final URL and headers of its response."""

    body: bytes
    url: str
    headers: Mapping[str, str]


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
    GET a URL and return its body, within a size limit and a deadline.

    See ``fetch_limited_response`` for the limits, arguments, and errors.
    """
    return fetch_limited_response(
        url,
        timeout=timeout,
        max_bytes=max_bytes,
        deadline=deadline,
        headers=headers,
        params=params,
    ).body


def fetch_limited_response(
    url: str,
    *,
    timeout: float,
    max_bytes: int,
    deadline: Optional[float] = None,
    headers: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
) -> FetchedResponse:
    """
    GET a URL and return its body, final URL, and headers, within limits.

    Unlike a plain ``requests.get``, the body is streamed and the read stops as
    soon as it passes ``max_bytes`` (counted both as received and after gzip or
    deflate decoding, so a compressed response cannot expand past the limit),
    and the body must finish arriving within ``deadline`` seconds of the start
    (``timeout`` alone bounds each read, not the total). The deadline is checked
    after each socket read of the body; the connect and the response headers
    are bounded only by ``timeout`` per read.

    Redirects (at most 5) are followed here, not by ``requests``, which reads
    the whole body of each redirect response with no limit (see ``_send``). A
    redirect body is never read, and credential headers (``Authorization``,
    ``Cookie``) are dropped once a redirect leaves the scheme, host, and port
    of the URL.

    Args:
        url: URL to fetch
        timeout: Connect and per-read timeout in seconds
        max_bytes: Largest body to accept
        deadline: Total time allowed in seconds; defaults to ``timeout``
        headers: Request headers
        params: Query parameters

    Returns:
        The body (decoded), the URL of the final response, and its headers

    Raises:
        requests.RequestException: On connection errors, non-2xx statuses, more
            than 5 redirects, and bodies that do not decode
        ResponseTooLarge: If the body is larger than ``max_bytes``
        FetchDeadlineExceeded: If the transfer takes longer than ``deadline``
        UnsupportedContentEncoding: If the body uses another Content-Encoding
    """
    limit = deadline if deadline is not None else timeout
    start = _now()
    request_headers = {**(headers or {}), "Accept-Encoding": _ACCEPT_ENCODING}
    origin = _origin(url)

    with requests.Session() as session:
        for _ in range(_MAX_REDIRECTS + 1):
            with _send(session, url, request_headers, params, timeout) as response:
                location = response.headers.get("Location")
                if response.status_code in _REDIRECT_STATUSES and location:
                    # Leave the redirect body unread; closing drops the connection.
                    if _now() - start > limit:
                        raise FetchDeadlineExceeded()
                    url = urljoin(response.url, location)
                    params = None  # already part of response.url
                    if _origin(url) != origin:
                        request_headers = {
                            name: value
                            for name, value in request_headers.items()
                            if name.lower() not in _CREDENTIAL_HEADERS
                        }
                    continue

                response.raise_for_status()

                declared = response.headers.get("Content-Length", "")
                if declared.isdigit() and int(declared) > max_bytes:
                    raise ResponseTooLarge()

                decoder = _decoder_for(response.headers.get("Content-Encoding", ""))
                try:
                    body = _read_body(response.raw, decoder, start, limit, max_bytes)
                except ReadTimeoutError as e:
                    raise requests.ConnectionError() from e
                except ProtocolError as e:
                    raise requests.exceptions.ChunkedEncodingError() from e
                except Urllib3SSLError as e:
                    raise requests.exceptions.SSLError() from e
                except zlib.error as e:
                    raise requests.exceptions.ContentDecodingError() from e
                return FetchedResponse(body, response.url, response.headers)

        raise requests.TooManyRedirects()


def _read_body(
    raw: Any,
    decoder: Optional[_BodyDecoder],
    start: float,
    limit: float,
    max_bytes: int,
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
        tail = decoder.finish()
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
