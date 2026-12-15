"""Tests for the bounded HTTP fetch helper."""

import gzip
import logging
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest
import requests
import responses

from src.utils.http import (
    FetchDeadlineExceeded,
    ResponseTooLarge,
    UnsupportedContentEncoding,
    fetch_limited,
    redact_url,
    redact_urls_in_text,
    safe_error_summary,
    url_origin,
)

URL = "https://example.com/data"


class _TrickleHandler(BaseHTTPRequestHandler):
    """
    Sends a 100-byte body one byte every 50 ms (5 s in all).

    ``/redirect`` sends that body with a 302 to ``/ok``, which answers at once.
    ``/trailers`` sends a chunked body, then a trailer line every 50 ms (5 s);
    ``/trailers-close`` does the same with ``Connection: close``, for which
    ``http.client`` detaches the socket from the connection.
    """

    def do_GET(self):  # noqa: N802 — name fixed by BaseHTTPRequestHandler
        if self.path in ("/trailers", "/trailers-close"):
            self.close_connection = True
            close = b"Connection: close\r\n" if self.path == "/trailers-close" else b""
            try:
                self.wfile.write(
                    b"HTTP/1.1 200 OK\r\n"
                    + close
                    + b"Transfer-Encoding: chunked\r\n\r\n"
                    b"4\r\ndata\r\n0\r\n"
                )
                for i in range(100):
                    self.wfile.write(f"X-Pad-{i}: x\r\n".encode())
                    self.wfile.flush()
                    time.sleep(0.05)
                self.wfile.write(b"\r\n")
            except BrokenPipeError, ConnectionResetError:
                pass
            return
        if self.path.split("?")[0] == "/ok":
            self.send_response(200)
            self.send_header("Content-Length", "4")
            self.end_headers()
            self.wfile.write(b"done")
            return
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/ok")
        else:
            self.send_response(200)
        self.send_header("Content-Length", "100")
        self.end_headers()
        try:
            for _ in range(100):
                self.wfile.write(b"x")
                self.wfile.flush()
                time.sleep(0.05)
        except BrokenPipeError, ConnectionResetError:
            pass

    def log_message(self, format, *args):  # noqa: A002 — silence test output
        pass


@pytest.fixture
def trickle_url():
    """A loopback server whose body arrives one byte at a time."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _TrickleHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/"
    server.shutdown()
    server.server_close()


class TestFetchLimited:
    """Tests for fetch_limited."""

    @responses.activate
    def test_returns_body_within_limit(self):
        responses.add(responses.GET, URL, body=b"hello", status=200)

        assert fetch_limited(URL, timeout=5, max_bytes=10) == b"hello"

    @responses.activate
    def test_passes_headers_and_params(self):
        responses.add(responses.GET, URL, body=b"ok", status=200)

        fetch_limited(
            URL,
            headers={"Authorization": "Bearer t"},
            params={"q": "x"},
            timeout=5,
            max_bytes=10,
        )

        request = responses.calls[0].request
        assert request.headers["Authorization"] == "Bearer t"
        assert "q=x" in request.url

    @responses.activate
    def test_body_over_limit_raises(self):
        responses.add(responses.GET, URL, body=b"x" * 100, status=200)

        with pytest.raises(ResponseTooLarge):
            fetch_limited(URL, timeout=5, max_bytes=10)

    @responses.activate
    def test_declared_length_over_limit_raises(self):
        responses.add(
            responses.GET,
            URL,
            body=b"x",
            status=200,
            headers={"Content-Length": "999999"},
            auto_calculate_content_length=False,
        )

        with pytest.raises(ResponseTooLarge):
            fetch_limited(URL, timeout=5, max_bytes=10)

    @responses.activate
    def test_http_error_status_raises(self):
        responses.add(responses.GET, URL, status=500)

        with pytest.raises(requests.HTTPError):
            fetch_limited(URL, timeout=5, max_bytes=10)

    @responses.activate
    def test_total_deadline_exceeded_raises(self):
        responses.add(responses.GET, URL, body=b"x" * 5, status=200)

        # Start at t=0; every later reading is past the 1 s deadline.
        with patch("src.utils.http._now", side_effect=[0.0] + [5.0] * 10):
            with pytest.raises(FetchDeadlineExceeded):
                fetch_limited(URL, timeout=5, max_bytes=10, deadline=1)

    def test_trickled_body_stops_at_deadline(self, trickle_url):
        # Each byte arrives well inside the 2 s per-read timeout, so only the
        # total deadline can stop this transfer before its 5 s end.
        started = time.monotonic()
        with pytest.raises(FetchDeadlineExceeded):
            fetch_limited(trickle_url, timeout=2, max_bytes=1000, deadline=0.5)
        assert time.monotonic() - started < 2

    @responses.activate
    def test_requests_only_decodable_encodings(self):
        responses.add(responses.GET, URL, body=b"ok", status=200)

        fetch_limited(URL, headers={"Accept-Encoding": "br"}, timeout=5, max_bytes=10)

        assert responses.calls[0].request.headers["Accept-Encoding"] == "gzip, deflate"

    @responses.activate
    def test_gzip_body_is_decoded(self):
        responses.add(
            responses.GET,
            URL,
            body=gzip.compress(b"hello"),
            status=200,
            headers={"Content-Encoding": "gzip"},
        )

        assert fetch_limited(URL, timeout=5, max_bytes=50) == b"hello"

    @responses.activate
    def test_gzip_body_over_limit_after_decoding_raises(self):
        compressed = gzip.compress(b"x" * 100_000)
        assert len(compressed) < 1000
        responses.add(
            responses.GET,
            URL,
            body=compressed,
            status=200,
            headers={"Content-Encoding": "gzip"},
        )

        with pytest.raises(ResponseTooLarge):
            fetch_limited(URL, timeout=5, max_bytes=1000)

    @responses.activate
    def test_corrupt_gzip_raises_request_exception(self):
        responses.add(
            responses.GET,
            URL,
            body=b"not gzip at all",
            status=200,
            headers={"Content-Encoding": "gzip"},
        )

        with pytest.raises(requests.RequestException):
            fetch_limited(URL, timeout=5, max_bytes=100)

    @responses.activate
    def test_unsupported_encoding_raises(self):
        responses.add(
            responses.GET,
            URL,
            body=b"\x00\x01",
            status=200,
            headers={"Content-Encoding": "br"},
        )

        with pytest.raises(UnsupportedContentEncoding):
            fetch_limited(URL, timeout=5, max_bytes=10)

    def test_redirect_body_is_not_read(self, trickle_url):
        # The 302 body takes 5 s to arrive; following the redirect must not wait
        # for it (requests' own redirect handling reads it in full).
        started = time.monotonic()
        body = fetch_limited(
            trickle_url + "redirect", timeout=2, max_bytes=1000, deadline=3
        )
        assert body == b"done"
        assert time.monotonic() - started < 2

    @responses.activate
    def test_credentials_dropped_on_cross_origin_redirect(self):
        responses.add(
            responses.GET,
            URL,
            status=302,
            headers={"Location": "https://other.example.net/x"},
        )
        responses.add(responses.GET, "https://other.example.net/x", body=b"ok")

        body = fetch_limited(
            URL,
            headers={"Authorization": "Bearer t", "Cookie": "c=1"},
            timeout=5,
            max_bytes=10,
        )

        assert body == b"ok"
        second = responses.calls[1].request.headers
        assert "Authorization" not in second
        assert "Cookie" not in second

    @responses.activate
    def test_credentials_dropped_on_scheme_downgrade(self):
        responses.add(
            responses.GET,
            URL,
            status=301,
            headers={"Location": "http://example.com/data"},
        )
        responses.add(responses.GET, "http://example.com/data", body=b"ok")

        fetch_limited(
            URL, headers={"Authorization": "Bearer t"}, timeout=5, max_bytes=10
        )

        assert "Authorization" not in responses.calls[1].request.headers

    @responses.activate
    def test_credentials_kept_on_same_origin_redirect(self):
        responses.add(responses.GET, URL, status=302, headers={"Location": "/data/v2"})
        responses.add(responses.GET, "https://example.com/data/v2", body=b"ok")

        fetch_limited(
            URL, headers={"Authorization": "Bearer t"}, timeout=5, max_bytes=10
        )

        assert responses.calls[1].request.headers["Authorization"] == "Bearer t"

    @responses.activate
    def test_redirect_loop_raises(self):
        responses.add(responses.GET, URL, status=302, headers={"Location": URL})

        with pytest.raises(requests.TooManyRedirects):
            fetch_limited(URL, timeout=5, max_bytes=10)

        assert len(responses.calls) == 6

    @responses.activate
    def test_multi_member_gzip_is_decoded_in_full(self):
        responses.add(
            responses.GET,
            URL,
            body=gzip.compress(b"first ") + gzip.compress(b"second"),
            status=200,
            headers={"Content-Encoding": "gzip"},
        )

        assert fetch_limited(URL, timeout=5, max_bytes=100) == b"first second"

    @responses.activate
    def test_truncated_gzip_raises(self):
        responses.add(
            responses.GET,
            URL,
            body=gzip.compress(b"hello " * 50)[:-8],  # trailer cut off
            status=200,
            headers={"Content-Encoding": "gzip"},
        )

        with pytest.raises(requests.exceptions.ContentDecodingError):
            fetch_limited(URL, timeout=5, max_bytes=1000)

    @responses.activate
    def test_deflate_with_trailing_data_raises(self):
        responses.add(
            responses.GET,
            URL,
            body=zlib.compress(b"hello") + b"trailing",
            status=200,
            headers={"Content-Encoding": "deflate"},
        )

        with pytest.raises(requests.exceptions.ContentDecodingError):
            fetch_limited(URL, timeout=5, max_bytes=100)

    @responses.activate
    @pytest.mark.parametrize("encoding", ["gzip", "deflate"])
    def test_empty_compressed_body_raises(self, encoding):
        responses.add(
            responses.GET,
            URL,
            body=b"",
            status=200,
            headers={"Content-Encoding": encoding},
        )

        with pytest.raises(requests.exceptions.ContentDecodingError):
            fetch_limited(URL, timeout=5, max_bytes=10)

    @responses.activate
    def test_cookie_set_on_redirect_is_sent_on_same_origin(self):
        responses.add(
            responses.GET,
            URL,
            status=302,
            headers={"Location": "/data/v2", "Set-Cookie": "s=abc; Path=/"},
        )
        responses.add(responses.GET, "https://example.com/data/v2", body=b"ok")

        assert fetch_limited(URL, timeout=5, max_bytes=10) == b"ok"
        assert responses.calls[1].request.headers["Cookie"] == "s=abc"

    @responses.activate
    def test_cookie_set_on_redirect_is_not_sent_off_origin(self):
        responses.add(
            responses.GET,
            URL,
            status=302,
            headers={"Location": "https://other.example.net/x", "Set-Cookie": "s=abc"},
        )
        responses.add(responses.GET, "https://other.example.net/x", body=b"ok")

        fetch_limited(URL, timeout=5, max_bytes=10)

        assert "Cookie" not in responses.calls[1].request.headers

    @pytest.mark.parametrize("path", ["trailers", "trailers-close"])
    def test_endless_chunked_trailers_stop_at_deadline(self, trickle_url, path):
        # All trailer lines are read inside one read1() call, so only the
        # watchdog can end it before the server's 5 s of trailers.
        started = time.monotonic()
        with pytest.raises(FetchDeadlineExceeded):
            fetch_limited(trickle_url + path, timeout=2, max_bytes=1000, deadline=0.5)
        assert time.monotonic() - started < 2

    @responses.activate
    def test_credentials_dropped_when_parsers_disagree_on_host(self):
        # urlsplit reads this Location's host as example.com (the origin);
        # requests connects to evil.example. The bearer token must not go there.
        responses.add(
            responses.GET,
            URL,
            status=302,
            headers={"Location": "https://evil.example\\@example.com/x"},
        )
        responses.add(
            responses.GET, "https://evil.example/%5C@example.com/x", body=b"ok"
        )

        fetch_limited(
            URL, headers={"Authorization": "Bearer t"}, timeout=5, max_bytes=10
        )

        assert responses.calls[1].request.url.startswith("https://evil.example/")
        assert "Authorization" not in responses.calls[1].request.headers

    @pytest.mark.parametrize(
        "status, headers",
        [(302, {}), (300, {}), (304, {}), (301, {"Location": ""})],
    )
    @responses.activate
    def test_non_2xx_without_redirect_raises(self, status, headers):
        responses.add(responses.GET, URL, status=status, headers=headers, body=b"page")

        with pytest.raises(requests.HTTPError) as excinfo:
            fetch_limited(URL, timeout=5, max_bytes=10)

        assert safe_error_summary(excinfo.value) == f"HTTPError (HTTP {status})"


class TestLibraryLogRedaction:
    """URLs that urllib3 logs itself lose their path, query, and user info."""

    def test_header_parse_warning_is_redacted(self, caplog):
        url = "https://api.example.com/data/2.5/weather?q=x&appid=SECRETKEY123"
        with caplog.at_level("WARNING", logger="urllib3"):
            logging.getLogger("urllib3.connection").warning(
                "Failed to parse headers (url=%s): %s", url, "bad header"
            )

        assert "SECRETKEY123" not in caplog.text
        assert "https://api.example.com/..." in caplog.text

    def test_request_debug_line_is_redacted(self, trickle_url, caplog):
        with caplog.at_level("DEBUG", logger="urllib3"):
            fetch_limited(
                trickle_url + "ok?token=SECRETKEY123", timeout=2, max_bytes=100
            )

        assert "127.0.0.1" in caplog.text  # the request line was logged
        assert "SECRETKEY123" not in caplog.text

    def test_traceback_is_replaced_by_redacted_summary(self, caplog):
        try:
            raise ValueError(
                "unparsed_data=b'X-Echo: https://api.example.com/w?appid=SECRETKEY123'"
            )
        except ValueError:
            with caplog.at_level("WARNING", logger="urllib3"):
                logging.getLogger("urllib3.connection").warning(
                    "Failed to parse headers (url=%s): %s",
                    "https://api.example.com/w?appid=SECRETKEY123",
                    "bad header",
                    exc_info=True,
                )

        assert "SECRETKEY123" not in caplog.text
        assert "ValueError" in caplog.text  # the exception type is kept
        assert "Traceback" not in caplog.text  # the frames are not

    def test_redact_urls_in_text(self):
        text = (
            "Redirecting https://u:pw@a.example/x?t=SECRET -> /y?t=SECRET2 "
            "(url='/feed/SECRETPATH')"
        )

        redacted = redact_urls_in_text(text)

        for secret in ("pw", "SECRET", "SECRETPATH"):
            assert secret not in redacted
        assert redacted.startswith("Redirecting https://a.example/... -> /...")


class TestUrlHelpers:
    """Tests for url_origin and redact_url."""

    def test_url_origin_uses_the_connecting_parser(self):
        assert url_origin("https://evil.example\\@files.slack.com/x") == (
            "https",
            "evil.example",
            443,
        )
        assert url_origin("HTTP://Example.COM/a") == ("http", "example.com", 80)
        assert url_origin("not a url") is None

    def test_redact_url_keeps_scheme_and_host_only(self):
        url = "https://user:pw@feeds.example.com:8443/private/SECRETPATH?token=SECRET#x"

        assert redact_url(url) == "https://feeds.example.com:8443/..."

    def test_redact_url_unparseable(self):
        assert redact_url("https://example.com:bad/") == "<unparseable URL>"


class TestSafeErrorSummary:
    """Tests for safe_error_summary."""

    @responses.activate
    def test_http_error_omits_url_and_query(self):
        secret_url = "https://api.example.com/weather?appid=SECRETKEY123"
        responses.add(responses.GET, secret_url, status=401)

        with pytest.raises(requests.HTTPError) as excinfo:
            fetch_limited(secret_url, timeout=5, max_bytes=10)

        summary = safe_error_summary(excinfo.value)
        assert "SECRETKEY123" not in summary
        assert "appid" not in summary
        assert "401" in summary

    def test_connection_error_omits_message(self):
        err = requests.ConnectionError(
            "Max retries exceeded with url: /weather?appid=SECRETKEY123"
        )

        summary = safe_error_summary(err)
        assert "SECRETKEY123" not in summary
        assert summary == "ConnectionError"

    def test_limit_errors_are_named(self):
        assert safe_error_summary(ResponseTooLarge()) == "ResponseTooLarge"
