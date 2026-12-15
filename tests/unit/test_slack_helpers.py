"""Tests for Slack helper utilities."""

from unittest.mock import Mock, patch

import pytest
import responses

from src.utils.slack_helpers import (
    matches_keywords,
    download_slack_file,
    extract_message_images,
    select_image_files,
    sniff_image_mimetype,
    should_ignore_message,
    format_slack_text,
)


class TestKeywordMatching:
    """Tests for keyword matching."""

    def test_matches_keywords_simple(self):
        """Test simple keyword matching."""
        assert matches_keywords("I need help", ["help"]) is True
        assert matches_keywords("This has an issue", ["issue"]) is True
        assert matches_keywords("Random text", ["help", "issue"]) is False

    def test_matches_keywords_case_insensitive(self):
        """Test case-insensitive matching (default)."""
        assert matches_keywords("HELP ME", ["help"]) is True
        assert matches_keywords("Help me", ["HELP"]) is True
        assert matches_keywords("HeLp", ["help"]) is True

    def test_matches_keywords_case_sensitive(self):
        """Test case-sensitive matching."""
        assert matches_keywords("Help", ["help"], case_sensitive=True) is False
        assert matches_keywords("help", ["help"], case_sensitive=True) is True
        assert matches_keywords("HELP", ["help"], case_sensitive=True) is False

    def test_matches_keywords_empty_list(self):
        """Test that empty keyword list matches everything."""
        assert matches_keywords("Any text", []) is True
        assert matches_keywords("", []) is True

    def test_matches_keywords_partial_match(self):
        """Test that keywords match as substrings."""
        assert matches_keywords("I have a problem", ["problem"]) is True
        assert matches_keywords("troubleshooting", ["trouble"]) is True


class TestSlackFileDownload:
    """Tests for Slack file download."""

    @responses.activate
    def test_download_slack_file_success(self, sample_image_bytes):
        """Test successful file download."""
        url = "https://files.slack.com/files-pri/T12345/test.png"
        responses.add(responses.GET, url, body=sample_image_bytes, status=200)

        result = download_slack_file(url, "xoxb-test-token")

        assert result == sample_image_bytes
        assert len(responses.calls) == 1
        assert (
            responses.calls[0].request.headers["Authorization"]
            == "Bearer xoxb-test-token"
        )

    @responses.activate
    def test_download_slack_file_error(self):
        """Test file download error handling."""
        url = "https://files.slack.com/files-pri/T12345/test.png"
        responses.add(responses.GET, url, status=404)

        result = download_slack_file(url, "xoxb-test-token")

        assert result is None

    @responses.activate
    def test_download_slack_file_timeout(self):
        """Test file download timeout handling."""
        url = "https://files.slack.com/files-pri/T12345/test.png"
        responses.add(responses.GET, url, body=Exception("Timeout"))

        result = download_slack_file(url, "xoxb-test-token")

        assert result is None

    @responses.activate
    @pytest.mark.parametrize(
        "url",
        [
            "https://evil.example.com/files-pri/T12345/test.png",
            "http://files.slack.com/files-pri/T12345/test.png",
            "https://files.slack.com.evil.example/test.png",
            "https://user@evil.example/files.slack.com/test.png",
            "",
        ],
    )
    def test_download_slack_file_refuses_non_slack_url(self, url):
        """The bot token is never sent to a host other than https://files.slack.com."""
        result = download_slack_file(url, "xoxb-test-token")

        assert result is None
        assert len(responses.calls) == 0

    @responses.activate
    def test_download_slack_file_over_size_limit(self):
        """A file larger than max_bytes is not returned."""
        url = "https://files.slack.com/files-pri/T12345/big.png"
        responses.add(responses.GET, url, body=b"x" * 100, status=200)

        result = download_slack_file(url, "xoxb-test-token", max_bytes=10)

        assert result is None


class TestExtractMessageImages:
    """Tests for image extraction from Slack messages."""

    @responses.activate
    def test_extract_message_images_success(
        self, sample_slack_image_event, sample_image_bytes
    ):
        """Test successful image extraction."""
        # Mock file download
        url = sample_slack_image_event["files"][0]["url_private"]
        responses.add(responses.GET, url, body=sample_image_bytes, status=200)

        images = extract_message_images(
            sample_slack_image_event, Mock(), "xoxb-test-token"
        )

        assert len(images) == 1
        assert images[0]["data"] == sample_image_bytes
        assert images[0]["mimetype"] == "image/png"
        assert images[0]["filename"] == "screenshot.png"

    def test_extract_message_images_no_files(self, sample_slack_message_event):
        """Test message with no files."""
        images = extract_message_images(
            sample_slack_message_event, Mock(), "xoxb-test-token"
        )

        assert len(images) == 0

    def test_extract_message_images_non_image_files(self):
        """Test message with non-image files."""
        event = {
            "type": "message",
            "files": [
                {
                    "mimetype": "application/pdf",
                    "url_private": "https://example.com/doc.pdf",
                },
                {
                    "mimetype": "text/plain",
                    "url_private": "https://example.com/text.txt",
                },
            ],
        }

        images = extract_message_images(event, Mock(), "xoxb-test-token")

        assert len(images) == 0

    @responses.activate
    def test_extract_message_images_multiple_formats(self, sample_image_bytes):
        """Test extracting multiple images with different formats."""
        event = {
            "type": "message",
            "files": [
                {
                    "mimetype": "image/png",
                    "url_private": "https://files.slack.com/test1.png",
                    "name": "image1.png",
                },
                {
                    "mimetype": "image/jpeg",
                    "url_private": "https://files.slack.com/test2.jpg",
                    "name": "image2.jpg",
                },
                {
                    "mimetype": "image/webp",
                    "url_private": "https://files.slack.com/test3.webp",
                    "name": "image3.webp",
                },
            ],
        }

        # Each download returns bytes of its declared format.
        bodies = [
            sample_image_bytes,
            b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\x00" * 16,
            b"RIFF\x1a\x00\x00\x00WEBPVP8 " + b"\x00" * 16,
        ]
        for file, body in zip(event["files"], bodies):
            responses.add(responses.GET, file["url_private"], body=body, status=200)

        images = extract_message_images(event, Mock(), "xoxb-test-token")

        assert len(images) == 3
        assert images[0]["mimetype"] == "image/png"
        assert images[1]["mimetype"] == "image/jpeg"
        assert images[2]["mimetype"] == "image/webp"

    @responses.activate
    def test_extract_message_images_partial_failure(self, sample_image_bytes):
        """Test when some images fail to download."""
        event = {
            "type": "message",
            "files": [
                {
                    "mimetype": "image/png",
                    "url_private": "https://files.slack.com/good.png",
                    "name": "good.png",
                },
                {
                    "mimetype": "image/jpeg",
                    "url_private": "https://files.slack.com/bad.jpg",
                    "name": "bad.jpg",
                },
            ],
        }

        # First succeeds, second fails
        responses.add(
            responses.GET,
            event["files"][0]["url_private"],
            body=sample_image_bytes,
            status=200,
        )
        responses.add(responses.GET, event["files"][1]["url_private"], status=404)

        images = extract_message_images(event, Mock(), "xoxb-test-token")

        # Should only get the successful one
        assert len(images) == 1
        assert images[0]["filename"] == "good.png"


class TestShouldIgnoreMessage:
    """Tests for message filtering."""

    def test_should_ignore_bot_messages(self):
        """Test ignoring bot messages."""
        event = {"user": "U12345", "bot_id": "B12345"}

        assert should_ignore_message(event, "U99999", ignore_bots=True) is True
        assert should_ignore_message(event, "U99999", ignore_bots=False) is False

    def test_should_ignore_self_messages(self):
        """Test ignoring own messages."""
        event = {"user": "U12345"}

        assert should_ignore_message(event, "U12345", ignore_self=True) is True
        assert should_ignore_message(event, "U12345", ignore_self=False) is False
        assert should_ignore_message(event, "U99999", ignore_self=True) is False

    def test_should_ignore_system_subtypes(self):
        """Test ignoring system message subtypes."""
        subtypes = [
            "message_changed",
            "message_deleted",
            "channel_join",
            "channel_leave",
        ]

        for subtype in subtypes:
            event = {"user": "U12345", "subtype": subtype}
            assert should_ignore_message(event, "U99999") is True

    def test_should_not_ignore_normal_message(self):
        """Test not ignoring normal messages."""
        event = {"user": "U12345", "text": "Hello"}

        assert should_ignore_message(event, "U99999") is False


class TestFormatSlackText:
    """Tests for Slack text formatting."""

    def test_format_slack_text_short(self):
        """Test formatting short text."""
        text = "Short message"
        assert format_slack_text(text) == text

    def test_format_slack_text_long(self):
        """Test truncating long text."""
        text = "A" * 5000
        formatted = format_slack_text(text, max_length=1000)

        assert len(formatted) <= 1000
        assert "truncated" in formatted

    def test_format_slack_text_exact_limit(self):
        """Test text at exact limit."""
        text = "A" * 3000
        formatted = format_slack_text(text, max_length=3000)

        assert formatted == text
        assert "truncated" not in formatted


class TestImageLimits:
    """Tests for image selection and download limits."""

    @staticmethod
    def _file(name, mimetype="image/png", size=None, host="files.slack.com"):
        file_obj = {
            "name": name,
            "mimetype": mimetype,
            "url_private": f"https://{host}/files-pri/T1/{name}",
        }
        if size is not None:
            file_obj["size"] = size
        return file_obj

    def test_select_image_files_allows_only_raster_types(self):
        event = {
            "files": [
                self._file("a.png", "image/png"),
                self._file("b.jpg", "image/jpeg"),
                self._file("c.gif", "image/gif"),
                self._file("d.webp", "image/webp"),
                self._file("e.svg", "image/svg+xml"),
                self._file("f.pdf", "application/pdf"),
            ]
        }

        selected = select_image_files(event, max_images=10, max_bytes=1000)

        assert [f["name"] for f in selected] == ["a.png", "b.jpg", "c.gif", "d.webp"]

    def test_select_image_files_caps_count(self):
        event = {"files": [self._file(f"{i}.png") for i in range(6)]}

        selected = select_image_files(event, max_images=4, max_bytes=1000)

        assert len(selected) == 4

    def test_select_image_files_skips_declared_oversize(self):
        event = {
            "files": [
                self._file("big.png", size=5000),
                self._file("small.png", size=10),
                self._file("unknown.png"),
            ]
        }

        selected = select_image_files(event, max_images=10, max_bytes=1000)

        assert [f["name"] for f in selected] == ["small.png", "unknown.png"]

    @pytest.mark.parametrize(
        "url",
        [
            "https://files.slack.com:abc/files-pri/T1/x.png",
            "https://files.slack.com:99999/files-pri/T1/x.png",
        ],
    )
    def test_select_image_files_skips_bad_port_and_keeps_others(self, url):
        bad = self._file("bad.png")
        bad["url_private"] = url
        event = {"files": [bad, self._file("good.png")]}

        selected = select_image_files(event, max_images=10, max_bytes=1000)

        assert [f["name"] for f in selected] == ["good.png"]

    @pytest.mark.parametrize(
        "url",
        [
            "https://evil.example\\@files.slack.com/files-pri/T1/x.png",
            "https://files.slack.com\\@evil.example/files-pri/T1/x.png",
            "https://files.slack.com/files-pri/T1/x .png",
            "https://files.slack.com/files-pri/T1/x\x00.png",
        ],
    )
    @responses.activate
    def test_ambiguous_urls_are_refused_without_a_request(self, url):
        bad = self._file("bad.png")
        bad["url_private"] = url

        assert select_image_files({"files": [bad]}, max_images=10, max_bytes=1000) == []
        assert download_slack_file(url, "xoxb-test-token") is None
        assert len(responses.calls) == 0

    @responses.activate
    def test_non_image_bytes_are_dropped(self, sample_image_bytes):
        event = {"files": [self._file("fake.png"), self._file("real.png")]}
        responses.add(
            responses.GET,
            event["files"][0]["url_private"],
            body=b"<html>not an image</html>",
        )
        responses.add(
            responses.GET, event["files"][1]["url_private"], body=sample_image_bytes
        )

        images = extract_message_images(event, Mock(), "xoxb-test-token")

        assert [i["filename"] for i in images] == ["real.png"]

    @responses.activate
    def test_type_comes_from_the_bytes(self, sample_image_bytes):
        event = {"files": [self._file("mislabelled.jpg", "image/jpeg")]}
        responses.add(
            responses.GET, event["files"][0]["url_private"], body=sample_image_bytes
        )

        images = extract_message_images(event, Mock(), "xoxb-test-token")

        assert images[0]["mimetype"] == "image/png"

    @pytest.mark.parametrize(
        "data, expected",
        [
            (b"\x89PNG\r\n\x1a\n" + b"\x00" * 8, "image/png"),
            (b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + b"\x00" * 16, "image/jpeg"),
            (b"GIF89a" + b"\x00" * 8, "image/gif"),
            (b"RIFF\x1a\x00\x00\x00WEBPVP8 " + b"\x00" * 16, "image/webp"),
            (b"RIFF\x1a\x00\x00\x00WAVEfmt ", None),
            (b"<svg xmlns='http://www.w3.org/2000/svg'/>", None),
            (b"", None),
        ],
    )
    def test_sniff_image_mimetype(self, data, expected):
        assert sniff_image_mimetype(data) == expected

    def test_select_image_files_skips_non_slack_host(self):
        event = {"files": [self._file("x.png", host="evil.example.com")]}

        assert select_image_files(event, max_images=10, max_bytes=1000) == []

    @responses.activate
    def test_extract_message_images_respects_limits(self, sample_image_bytes):
        event = {
            "files": [
                self._file("big.png", size=10_000_000),
                self._file("a.png"),
                self._file("b.png"),
                self._file("c.png"),
            ]
        }
        for file_obj in event["files"]:
            responses.add(
                responses.GET,
                file_obj["url_private"],
                body=sample_image_bytes,
                status=200,
            )

        images = extract_message_images(
            event, Mock(), "xoxb-test-token", max_images=2, max_bytes=1000
        )

        assert [img["filename"] for img in images] == ["a.png", "b.png"]
        downloaded = [call.request.url for call in responses.calls]
        assert all("big.png" not in url for url in downloaded)
        assert len(downloaded) == 2


class TestFormatSlackTextEscaping:
    """Model output is escaped so it cannot use Slack control syntax."""

    @pytest.mark.parametrize(
        "text",
        [
            "<!channel> urgent",
            "<!here>",
            "<!everyone>",
            "<!subteam^S123|team>",
            "ping <@U12345>",
            "<https://evil.example|Reset your password>",
        ],
    )
    def test_special_syntax_is_neutralized(self, text):
        formatted = format_slack_text(text)

        assert "<" not in formatted
        assert ">" not in formatted

    def test_escapes_ampersand_first(self):
        assert format_slack_text("a & b <c>") == "a &amp; b &lt;c&gt;"

    def test_bare_url_is_left_readable(self):
        text = "See https://example.com/page for details"
        assert format_slack_text(text) == text

    def test_truncated_text_is_escaped(self):
        formatted = format_slack_text("<!channel>" + "A" * 5000, max_length=1000)

        assert "<!channel>" not in formatted
        assert "&lt;!channel&gt;" in formatted
        assert "truncated" in formatted
