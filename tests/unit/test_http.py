"""Tests for the bounded HTTP fetch helper."""

from unittest.mock import patch

import pytest
import requests
import responses

from src.utils.http import (
    FetchDeadlineExceeded,
    ResponseTooLarge,
    fetch_limited,
    safe_error_summary,
)

URL = "https://example.com/data"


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
