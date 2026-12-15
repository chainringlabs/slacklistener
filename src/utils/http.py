"""Bounded HTTP fetches for untrusted remote content."""

import time
from typing import Any, Dict, Optional

import requests

_CHUNK_SIZE = 64 * 1024


def _now() -> float:
    """Monotonic clock (a function of its own so tests can control it)."""
    return time.monotonic()


class ResponseTooLarge(Exception):
    """The response body is larger than the caller's limit."""


class FetchDeadlineExceeded(Exception):
    """The response did not finish within the caller's total deadline."""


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
    soon as it passes ``max_bytes`` (counted after content decoding, so a
    compressed response cannot expand past the limit), and the whole transfer
    must finish within ``deadline`` seconds (``timeout`` alone bounds each read,
    not the total).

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
    """
    limit = deadline if deadline is not None else timeout
    start = _now()

    with requests.get(
        url, headers=headers, params=params, timeout=timeout, stream=True
    ) as response:
        response.raise_for_status()

        declared = response.headers.get("Content-Length", "")
        if declared.isdigit() and int(declared) > max_bytes:
            raise ResponseTooLarge()

        chunks = []
        total = 0
        for chunk in response.iter_content(chunk_size=_CHUNK_SIZE):
            total += len(chunk)
            if total > max_bytes:
                raise ResponseTooLarge()
            if _now() - start > limit:
                raise FetchDeadlineExceeded()
            chunks.append(chunk)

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
