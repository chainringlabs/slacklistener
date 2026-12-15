"""Slack helper utilities."""

import logging
import re
from typing import List, Optional, Dict, Any
from urllib.parse import urlsplit

from .http import fetch_limited, safe_error_summary, url_origin

logger = logging.getLogger(__name__)

# The only host the bot token is ever sent to.
SLACK_FILE_HOST = "files.slack.com"

# Characters on which URL parsers disagree (or that no valid URL holds).
_AMBIGUOUS_URL_CHARS = re.compile(r"[\\\s\x00-\x1f\x7f]")

# Raster image types that are sent to the LLM.
ALLOWED_IMAGE_MIMETYPES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp"}
)

DEFAULT_MAX_IMAGES = 4
DEFAULT_MAX_IMAGE_BYTES = 10 * 1024 * 1024
FILE_DOWNLOAD_TIMEOUT = 30


def matches_keywords(
    text: str, keywords: List[str], case_sensitive: bool = False
) -> bool:
    """
    Check if text contains any of the keywords.

    Args:
        text: Text to search in
        keywords: List of keywords to search for
        case_sensitive: Whether to use case-sensitive matching

    Returns:
        True if any keyword is found, False otherwise
    """
    if not keywords:
        # Empty keywords list means match everything
        return True

    search_text = text if case_sensitive else text.lower()

    for keyword in keywords:
        search_keyword = keyword if case_sensitive else keyword.lower()
        if search_keyword in search_text:
            logger.debug(f"Matched keyword: {keyword}")
            return True

    return False


def is_slack_file_url(url: str) -> bool:
    """
    Return True only for an https URL on Slack's file host.

    Both ``urlsplit`` and urllib3's parser (the one ``requests`` connects with)
    must read the URL as ``https://files.slack.com``. A URL with a backslash,
    whitespace, or a control character, on which they can disagree, is refused.
    """
    if not isinstance(url, str) or _AMBIGUOUS_URL_CHARS.search(url):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port  # raises ValueError for a non-numeric or out-of-range port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.hostname == SLACK_FILE_HOST
        and parts.username is None
        and port in (None, 443)
        and url_origin(url) == ("https", SLACK_FILE_HOST, 443)
    )


def sniff_image_mimetype(data: bytes) -> Optional[str]:
    """
    Return the allowed image type that ``data`` starts with, or None.

    Slack's ``mimetype`` is a label; the bytes decide what is sent to the model.
    """
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def download_slack_file(
    url: str, token: str, max_bytes: int = DEFAULT_MAX_IMAGE_BYTES
) -> Optional[bytes]:
    """
    Download a file from Slack.

    The bot token is sent only to ``https://files.slack.com``; any other URL is
    refused without a request.

    Args:
        url: Slack file URL
        token: Slack bot token
        max_bytes: Largest file to accept

    Returns:
        File bytes or None on error
    """
    if not is_slack_file_url(url):
        logger.warning("Refusing to download a file that is not on files.slack.com")
        return None
    try:
        headers = {"Authorization": f"Bearer {token}"}
        return fetch_limited(
            url,
            headers=headers,
            timeout=FILE_DOWNLOAD_TIMEOUT,
            deadline=FILE_DOWNLOAD_TIMEOUT,
            max_bytes=max_bytes,
        )
    except Exception as e:
        logger.error(f"Error downloading file from Slack: {safe_error_summary(e)}")
        return None


def select_image_files(
    event: Dict[str, Any],
    max_images: int = DEFAULT_MAX_IMAGES,
    max_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
) -> List[Dict[str, Any]]:
    """
    Choose the image files of a message to download, from metadata only.

    A file is chosen when its mimetype is an allowed raster type, its URL is on
    Slack's file host, and its declared size (when Slack gives one) is within
    ``max_bytes``. At most ``max_images`` files are chosen.

    Args:
        event: Slack message event
        max_images: Most files to choose
        max_bytes: Largest declared size to accept

    Returns:
        The chosen file objects, in message order
    """
    selected = []
    for file_obj in event.get("files", []):
        if len(selected) >= max_images:
            break
        if file_obj.get("mimetype", "") not in ALLOWED_IMAGE_MIMETYPES:
            continue
        if not is_slack_file_url(file_obj.get("url_private") or ""):
            continue
        size = file_obj.get("size")
        if isinstance(size, int) and size > max_bytes:
            logger.info(f"Skipping image over the size limit: {file_obj.get('name')}")
            continue
        selected.append(file_obj)
    return selected


def extract_message_images(
    event: Dict[str, Any],
    client: Any,
    bot_token: str,
    max_images: int = DEFAULT_MAX_IMAGES,
    max_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
) -> List[Dict[str, Any]]:
    """
    Download the images of a Slack message event, within limits.

    Args:
        event: Slack message event
        client: Slack client
        bot_token: Bot token for downloading files
        max_images: Most images to download
        max_bytes: Largest image to accept

    Returns:
        List of dicts with 'data' (bytes), 'mimetype' (str) and 'filename' (str)
    """
    images = []

    for file_obj in select_image_files(event, max_images, max_bytes):
        image_data = download_slack_file(
            file_obj["url_private"], bot_token, max_bytes=max_bytes
        )
        mimetype = sniff_image_mimetype(image_data) if image_data else None
        if image_data and mimetype is None:
            logger.warning(
                f"Skipping a file whose bytes are not an allowed image: "
                f"{file_obj.get('name')}"
            )
            continue
        if image_data:
            images.append(
                {
                    "data": image_data,
                    "mimetype": mimetype,
                    "filename": file_obj.get("name", "image"),
                }
            )
            logger.debug(f"Downloaded image: {file_obj.get('name')} ({mimetype})")
        else:
            logger.error(f"Failed to download image: {file_obj.get('name')}")

    return images


def should_ignore_message(
    event: Dict[str, Any],
    bot_user_id: str,
    ignore_bots: bool = True,
    ignore_self: bool = True,
) -> bool:
    """
    Determine if a message should be ignored.

    Args:
        event: Slack message event
        bot_user_id: This bot's user ID
        ignore_bots: Whether to ignore bot messages
        ignore_self: Whether to ignore own messages

    Returns:
        True if message should be ignored, False otherwise
    """
    # Check if message is from a bot
    if ignore_bots and event.get("bot_id"):
        return True

    # Check if message is from self
    user_id = event.get("user")
    if ignore_self and user_id == bot_user_id:
        return True

    # Ignore message subtypes we don't care about
    subtype = event.get("subtype")
    if subtype in [
        "message_changed",
        "message_deleted",
        "channel_join",
        "channel_leave",
    ]:
        return True

    return False


def escape_slack_text(text: str) -> str:
    """
    Escape the characters that Slack reads as control syntax.

    Slack's guidance for untrusted text: replace ``&``, ``<`` and ``>`` with
    entities. This disables special mentions (``<!channel>``, ``<!here>``),
    user and group mentions (``<@U…>``), and labelled links (``<url|label>``).
    Bare URLs still link and show their real address.
    """
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def format_slack_text(text: str, max_length: int = 3000) -> str:
    """
    Format untrusted text (model output) for posting to Slack.

    The text is truncated to ``max_length`` characters, then escaped.

    Args:
        text: Text to format
        max_length: Maximum length before escaping

    Returns:
        Formatted text
    """
    if len(text) > max_length:
        text = text[: max_length - 50] + "\n\n... (response truncated)"
    return escape_slack_text(text)
