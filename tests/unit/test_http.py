"""Tests for the bounded HTTP fetch helper."""

import gzip
import threading
import time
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
    safe_error_summary,
)

URL = "https://example.com/data"


class _TrickleHandler(BaseHTTPRequestHandler):
    """Sends a 100-byte body one byte every 50 ms (5 s in all)."""

    def do_GET(self):  # noqa: N802 — name fixed by BaseHTTPRequestHandler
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
