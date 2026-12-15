"""Bounded HTTP fetches for untrusted remote content."""

import logging
import re
import socket
import threading
import time
import traceback
import zlib
from typing import Any, Dict, Mapping, NamedTuple, Optional, Tuple
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
from requests.cookies import extract_cookies_to_jar
from urllib3.exceptions import ProtocolError, ReadTimeoutError
from urllib3.exceptions import SSLError as Urllib3SSLError
from urllib3.util import parse_url

_CHUNK_SIZE = 64 * 1024

# The encodings this module can decode under its own size limit. Asking for
# only these keeps servers from sending one (zstd, br) that it would refuse.
_ACCEPT_ENCODING = "gzip, deflate"

_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

# Headers that carry a credential: kept only while redirects stay on the origin.
_CREDENTIAL_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})

_DEFAULT_PORTS = {"http": 80, "https": 443}

# A URL (scheme, optional user info, host, then the rest) and a request path
# that starts after a space, quote, "(", or "=", as urllib3 writes them.
_URL_IN_TEXT = re.compile(
    r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)(?:[^@/\s\"']*@)?([^/\s\"'?#]*)[^\s\"']*"
)
_PATH_IN_TEXT = re.compile(r"(?<=[\s\"'(=])/[^\s\"']*")

# Every logger in urllib3 and requests that can write a request URL. A filter
# on a logger applies only to records made on that logger, so each is named.
_HTTP_LIBRARY_LOGGERS = (
    "requests",
    "urllib3",
    "urllib3.connection",
    "urllib3.connectionpool",
    "urllib3.contrib.pyopenssl",
    "urllib3.http2.connection",
    "urllib3.poolmanager",
    "urllib3.response",
    "urllib3.util.retry",
)


def redact_urls_in_text(text: str) -> str:
    """Keep only the scheme and host of each URL in ``text``; paths become ``/...``."""
    text = _URL_IN_TEXT.sub(r"\1\2/...", text)
    return _PATH_IN_TEXT.sub("/...", text)


class _RedactUrlsFilter(logging.Filter):
    """
    Strip paths, queries, and user info from URLs in HTTP library log records.

    urllib3 logs request URLs itself, before this module's error handling runs:
    ``Failed to parse headers (url=...)`` at WARNING, and each request line at
    DEBUG. A configured URL can carry a credential (``?appid=``, a private feed
    token), so those records are rewritten before any handler writes them.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 — a bad record must not break logging
            return True
        record.msg = redact_urls_in_text(message)
        record.args = None
        # A traceback can hold the URL too: urllib3's header-parse warning
        # carries the unparsed header data, which the server chooses. Keep a
        # redacted one-line summary of the exception and drop the frames.
        if record.exc_info:
            exc = record.exc_info[1]
            summary = (
                "".join(traceback.format_exception_only(type(exc), exc)).strip()
                if exc is not None
                else ""
            )
            record.exc_info = None
            record.exc_text = redact_urls_in_text(summary) or None
        elif record.exc_text:
            record.exc_text = redact_urls_in_text(record.exc_text)
        return True


def _install_log_redaction() -> None:
    """Add the URL filter to the HTTP library loggers, once."""
    for name in _HTTP_LIBRARY_LOGGERS:
        library_logger = logging.getLogger(name)
        if not any(isinstance(f, _RedactUrlsFilter) for f in library_logger.filters):
            library_logger.addFilter(_RedactUrlsFilter())


_install_log_redaction()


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
            # Zero bytes is not a gzip or deflate stream: it has no end marker.
            raise zlib.error("empty compressed body")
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


def url_origin(url: str) -> Optional[Tuple[str, str, int]]:
    """
    Return the scheme, host, and port that ``requests`` would connect to.

    This uses urllib3's parser, the one ``requests`` connects with. Python's
    ``urlsplit`` can disagree with it: for ``https://a.example\\@b.example/``
    ``urlsplit`` gives host ``b.example`` and urllib3 gives ``a.example``. A
    check on a host must use this function, or it checks a different host
    from the one the request goes to.

    Returns:
        ``(scheme, host, port)`` in lower case with the default port filled
        in, or None when the URL has no host or does not parse
    """
    try:
        parts = parse_url(url)
    except ValueError:
        return None
    scheme = (parts.scheme or "").lower()
    host = (parts.host or "").lower()
    port = parts.port or _DEFAULT_PORTS.get(scheme)
    if not scheme or not host or port is None:
        return None
    return scheme, host, port


def strip_userinfo(url: str) -> str:
    """Return ``url`` without a ``user:password@`` part, if it has one."""
    parts = urlsplit(url)
    return urlunsplit(parts._replace(netloc=parts.netloc.rpartition("@")[2]))


def redact_url(url: str) -> str:
    """
    Describe a URL for a log line: its scheme and host only.

    The user info, path, query, and fragment of a configured URL can hold a
    credential (``?token=``, a private feed path), so none of them is kept.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return "<unparseable URL>"
    netloc = f"{host}:{port}" if port else host
    return urlunsplit((parts.scheme, netloc, "/...", "", ""))


def _prepare(
    session: requests.Session,
    url: str,
    headers: Dict[str, str],
    params: Optional[Dict[str, Any]],
) -> requests.PreparedRequest:
    """Prepare one GET as ``Session.request`` would."""
    return session.prepare_request(
        requests.Request("GET", url, headers=headers, params=params)
    )


def _send(
    session: requests.Session,
    prepared: requests.PreparedRequest,
    timeout: float,
) -> requests.Response:
    """
    Send one GET, streamed, and return its response without following redirects.

    ``Session.send`` reads the whole body of a redirect response, with no limit,
    even when ``allow_redirects`` is False (to fill in ``Response.next``). The
    transport adapter does not, so the request goes to it directly, with the
    proxy, TLS, and netrc settings that ``Session.request`` would use.
    """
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

    A watchdog shuts the connection's socket down at the deadline, so a read
    that ``http.client`` holds open inside one call (an endless run of chunked
    trailer lines, a long chunk-size line) ends there too.

    Redirects (at most 5) are followed here, not by ``requests``, which reads
    the whole body of each redirect response with no limit (see ``_send``). A
    redirect body is never read, and credential headers (``Authorization``,
    ``Cookie``) are dropped once a request would go to another scheme, host,
    or port than the first one, as ``url_origin`` parses the prepared URL. Any
    final status outside 2xx is an error.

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
    origin = None
    send_credentials = True

    with requests.Session() as session:
        for _ in range(_MAX_REDIRECTS + 1):
            prepared = _prepare(session, url, request_headers, params)
            # Compare origins of the prepared URL, the one the request goes to.
            if origin is None:
                origin = url_origin(prepared.url)
            elif send_credentials and url_origin(prepared.url) != origin:
                send_credentials = False  # and never again on this fetch
            if not send_credentials:
                for name in list(prepared.headers):
                    if name.lower() in _CREDENTIAL_HEADERS:
                        del prepared.headers[name]

            with _send(session, prepared, timeout) as response:
                # Keep cookies a redirect sets for the next hop, as Session.send
                # would; the jar sends each only to its domain, and the
                # credential stripping above still applies once off-origin.
                extract_cookies_to_jar(session.cookies, prepared, response.raw)
                status = response.status_code
                location = response.headers.get("Location")
                if status in _REDIRECT_STATUSES and location:
                    # Leave the redirect body unread; closing drops the connection.
                    if _now() - start > limit:
                        raise FetchDeadlineExceeded()
                    url = urljoin(response.url, location)
                    params = None  # already part of response.url
                    continue

                if not 200 <= status < 300:
                    # No URL in the message: it can carry a credential.
                    raise requests.HTTPError(f"HTTP {status}", response=response)

                declared = response.headers.get("Content-Length", "")
                if declared.isdigit() and int(declared) > max_bytes:
                    raise ResponseTooLarge()

                decoder = _decoder_for(response.headers.get("Content-Encoding", ""))
                fired = threading.Event()
                watchdog = _start_watchdog(
                    response.raw, limit - (_now() - start), fired
                )
                try:
                    body = _read_body(
                        response.raw, decoder, start, limit, max_bytes, fired
                    )
                except (ReadTimeoutError, ProtocolError, Urllib3SSLError) as e:
                    if fired.is_set():
                        raise FetchDeadlineExceeded() from e
                    raise _as_requests_error(e) from e
                except zlib.error as e:
                    if fired.is_set():
                        raise FetchDeadlineExceeded() from e
                    raise requests.exceptions.ContentDecodingError() from e
                finally:
                    watchdog.cancel()
                if fired.is_set():
                    # The socket may have been shut mid-body: never a success.
                    raise FetchDeadlineExceeded()
                return FetchedResponse(body, response.url, response.headers)

        raise requests.TooManyRedirects()


def _as_requests_error(exc: Exception) -> requests.RequestException:
    """Map a urllib3 read error to the ``requests`` error it would raise."""
    if isinstance(exc, ReadTimeoutError):
        return requests.ConnectionError()
    if isinstance(exc, Urllib3SSLError):
        return requests.exceptions.SSLError()
    return requests.exceptions.ChunkedEncodingError()


def _response_socket(raw: Any) -> Optional[socket.socket]:
    """
    Return the socket a urllib3 response reads from, or None.

    The response's own file is tried first: for a response that closes the
    connection (``Connection: close``, HTTP/1.0), ``http.client`` detaches the
    socket from the connection (``connection.sock`` is None), and the response
    keeps reading from it through its file.
    """
    fp = getattr(raw, "_fp", None)  # http.client.HTTPResponse
    buffered = getattr(fp, "fp", None)  # sock.makefile("rb"): a BufferedReader
    sock = getattr(getattr(buffered, "raw", None), "_sock", None)  # socket.SocketIO
    if not isinstance(sock, socket.socket):
        sock = getattr(getattr(raw, "connection", None), "sock", None)
    return sock if isinstance(sock, socket.socket) else None


def _start_watchdog(raw: Any, seconds: float, fired: threading.Event) -> Any:
    """
    Shut the response's socket down after ``seconds``, and set ``fired``.

    A shutdown wakes a read blocked on the socket, in any thread, with EOF.
    ``socket.socket.shutdown`` is called on the class, so for a TLS socket it
    does not go through ``SSLSocket.shutdown``, which also drops the TLS state
    that the reading thread is using.
    """
    sock = _response_socket(raw)

    def abort() -> None:
        fired.set()
        if sock is not None:
            try:
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except OSError:
                pass

    timer = threading.Timer(max(seconds, 0.0), abort)
    timer.daemon = True
    timer.start()
    return timer


def _read_body(
    raw: Any,
    decoder: Optional[_BodyDecoder],
    start: float,
    limit: float,
    max_bytes: int,
    fired: Optional[threading.Event] = None,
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
        if _now() - start > limit or (fired is not None and fired.is_set()):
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
