"""Tests for RSS Feed tool and factory integration."""

import json
import os
import tempfile
import time
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from src.tools.factory import create_tool
from src.tools.implementations.rssfeed import RSSFeedTool
from src.utils.http import FetchedResponse


@pytest.fixture(autouse=True)
def mock_feed_fetch():
    """Stub the bounded HTTP fetch; tests mock feedparser.parse for the content."""
    with patch(
        "src.tools.implementations.rssfeed.fetch_limited_response",
        return_value=FetchedResponse(b"<rss/>", "https://example.com/feed.xml", {}),
    ) as mock_fetch:
        yield mock_fetch


def _rss(*items: str, encoding: str = "utf-8") -> bytes:
    """A minimal RSS 2.0 document with one <item> per (title, link) pair."""
    body = "".join(
        f"<item><title>{title}</title><link>{link}</link></item>"
        for title, link in (item.split("|") for item in items)
    )
    return (
        f'<rss version="2.0"><channel><title>T</title>{body}</channel></rss>'
    ).encode(encoding)


class TestRSSFeedTool:
    """Tests for RSSFeedTool."""

    def test_initialization_with_defaults(self):
        """Test tool initialization with default values."""
        tool = RSSFeedTool(feed_urls=["https://example.com/feed.xml"])

        assert tool.feed_urls == ["https://example.com/feed.xml"]
        assert tool.data_file == "data/seen_articles.json"
        assert tool.max_stories == 10
        assert tool.get_name() == "RSSFeed"

    def test_initialization_with_custom_values(self):
        """Test tool initialization with custom values."""
        tool = RSSFeedTool(
            feed_urls=["https://feed1.com/rss", "https://feed2.com/rss"],
            data_file="custom/path/seen.json",
            max_stories=5,
        )

        assert len(tool.feed_urls) == 2
        assert tool.data_file == "custom/path/seen.json"
        assert tool.max_stories == 5

    @patch("src.tools.implementations.rssfeed.feedparser.parse")
    def test_execute_with_new_stories(self, mock_parse):
        """Test execution when new stories are found."""
        # Mock feed response
        mock_feed = MagicMock()
        mock_feed.bozo = False
        mock_feed.feed.get.return_value = "Test Feed"
        mock_feed.entries = [
            MagicMock(
                id="article-1",
                title="Test Article 1",
                link="https://example.com/article1",
                summary="<p>Summary of article 1</p>",
                published_parsed=(2024, 1, 15, 10, 30, 0, 0, 0, 0),
            ),
            MagicMock(
                id="article-2",
                title="Test Article 2",
                link="https://example.com/article2",
                summary="Summary of article 2",
                published_parsed=(2024, 1, 14, 9, 0, 0, 0, 0, 0),
            ),
        ]
        mock_parse.return_value = mock_feed

        with tempfile.TemporaryDirectory() as tmpdir:
            data_file = os.path.join(tmpdir, "seen.json")
            tool = RSSFeedTool(
                feed_urls=["https://example.com/feed.xml"],
                data_file=data_file,
                max_stories=10,
            )

            context = {"user_input": "get news"}
            result = tool.execute(context)

            # Verify result contains story info
            assert "NEW STORIES" in result
            assert "Test Article 1" in result
            assert "Test Article 2" in result
            assert "Test Feed" in result

            # Verify seen IDs were saved
            assert os.path.exists(data_file)
            with open(data_file, "r") as f:
                data = json.load(f)
                assert "article-1" in data["seen_ids"]
                assert "article-2" in data["seen_ids"]

    @patch("src.tools.implementations.rssfeed.feedparser.parse")
    def test_execute_filters_seen_stories(self, mock_parse):
        """Test that previously seen stories are filtered out."""
        mock_feed = MagicMock()
        mock_feed.bozo = False
        mock_feed.feed.get.return_value = "Test Feed"
        mock_feed.entries = [
            MagicMock(
                id="article-1",
                title="Already Seen",
                link="https://example.com/article1",
                summary="Old article",
                published_parsed=None,
            ),
            MagicMock(
                id="article-new",
                title="New Article",
                link="https://example.com/new",
                summary="Fresh content",
                published_parsed=None,
            ),
        ]
        mock_parse.return_value = mock_feed

        with tempfile.TemporaryDirectory() as tmpdir:
            data_file = os.path.join(tmpdir, "seen.json")

            # Pre-populate with seen article
            with open(data_file, "w") as f:
                json.dump({"seen_ids": ["article-1"]}, f)

            tool = RSSFeedTool(
                feed_urls=["https://example.com/feed.xml"],
                data_file=data_file,
            )

            result = tool.execute({})

            assert "New Article" in result
            assert "Already Seen" not in result

    @patch("src.tools.implementations.rssfeed.feedparser.parse")
    def test_execute_respects_max_stories(self, mock_parse):
        """Test that max_stories limit is respected."""
        mock_feed = MagicMock()
        mock_feed.bozo = False
        mock_feed.feed.get.return_value = "Test Feed"
        mock_feed.entries = [
            MagicMock(
                id=f"article-{i}",
                title=f"Article {i}",
                link=f"https://example.com/article{i}",
                summary=f"Summary {i}",
                published_parsed=(2024, 1, i + 1, 10, 0, 0, 0, 0, 0),
            )
            for i in range(5)
        ]
        mock_parse.return_value = mock_feed

        with tempfile.TemporaryDirectory() as tmpdir:
            tool = RSSFeedTool(
                feed_urls=["https://example.com/feed.xml"],
                data_file=os.path.join(tmpdir, "seen.json"),
                max_stories=2,
            )

            result = tool.execute({})

            # Should only have 2 articles in the output
            assert result.count("[") == 2

    @patch("src.tools.implementations.rssfeed.feedparser.parse")
    def test_execute_handles_empty_feed(self, mock_parse):
        """Test handling of empty feeds."""
        mock_feed = MagicMock()
        mock_feed.bozo = False
        mock_feed.feed.get.return_value = "Empty Feed"
        mock_feed.entries = []
        mock_parse.return_value = mock_feed

        with tempfile.TemporaryDirectory() as tmpdir:
            tool = RSSFeedTool(
                feed_urls=["https://example.com/empty.xml"],
                data_file=os.path.join(tmpdir, "seen.json"),
            )

            result = tool.execute({})

            assert "No new stories found" in result

    @patch("src.tools.implementations.rssfeed.feedparser.parse")
    def test_execute_handles_feed_error(self, mock_parse):
        """Test handling of feed parsing errors."""
        mock_feed = MagicMock()
        mock_feed.bozo = True
        mock_feed.bozo_exception = Exception("Parse error")
        mock_feed.entries = []
        mock_parse.return_value = mock_feed

        with tempfile.TemporaryDirectory() as tmpdir:
            tool = RSSFeedTool(
                feed_urls=["https://example.com/bad.xml"],
                data_file=os.path.join(tmpdir, "seen.json"),
            )

            result = tool.execute({})

            # Should return no stories message (feed error is logged)
            assert "No new stories found" in result

    @patch("src.tools.implementations.rssfeed.feedparser.parse")
    def test_execute_multiple_feeds(self, mock_parse):
        """Test fetching from multiple feeds."""
        feed1 = MagicMock()
        feed1.bozo = False
        feed1.feed.get.return_value = "Feed 1"
        feed1.entries = [
            MagicMock(
                id="feed1-article",
                title="From Feed 1",
                link="https://feed1.com/article",
                summary="Content from feed 1",
                published_parsed=None,
            )
        ]

        feed2 = MagicMock()
        feed2.bozo = False
        feed2.feed.get.return_value = "Feed 2"
        feed2.entries = [
            MagicMock(
                id="feed2-article",
                title="From Feed 2",
                link="https://feed2.com/article",
                summary="Content from feed 2",
                published_parsed=None,
            )
        ]

        mock_parse.side_effect = [feed1, feed2]

        with tempfile.TemporaryDirectory() as tmpdir:
            tool = RSSFeedTool(
                feed_urls=["https://feed1.com/rss", "https://feed2.com/rss"],
                data_file=os.path.join(tmpdir, "seen.json"),
            )

            result = tool.execute({})

            assert "From Feed 1" in result
            assert "From Feed 2" in result
            assert "Feed 1" in result
            assert "Feed 2" in result

    def test_persistence_across_executions(self):
        """Test that seen IDs persist across tool executions."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_file = os.path.join(tmpdir, "seen.json")

            # First execution
            with patch(
                "src.tools.implementations.rssfeed.feedparser.parse"
            ) as mock_parse:
                mock_feed = MagicMock()
                mock_feed.bozo = False
                mock_feed.feed.get.return_value = "Test Feed"
                mock_feed.entries = [
                    MagicMock(
                        id="article-1",
                        title="First Article",
                        link="https://example.com/1",
                        summary="First",
                        published_parsed=None,
                    )
                ]
                mock_parse.return_value = mock_feed

                tool1 = RSSFeedTool(
                    feed_urls=["https://example.com/feed.xml"],
                    data_file=data_file,
                )
                result1 = tool1.execute({})
                assert "First Article" in result1

            # Second execution with new tool instance
            with patch(
                "src.tools.implementations.rssfeed.feedparser.parse"
            ) as mock_parse:
                mock_feed = MagicMock()
                mock_feed.bozo = False
                mock_feed.feed.get.return_value = "Test Feed"
                mock_feed.entries = [
                    MagicMock(
                        id="article-1",
                        title="First Article",
                        link="https://example.com/1",
                        summary="First",
                        published_parsed=None,
                    ),
                    MagicMock(
                        id="article-2",
                        title="Second Article",
                        link="https://example.com/2",
                        summary="Second",
                        published_parsed=None,
                    ),
                ]
                mock_parse.return_value = mock_feed

                tool2 = RSSFeedTool(
                    feed_urls=["https://example.com/feed.xml"],
                    data_file=data_file,
                )
                result2 = tool2.execute({})

                # First article should not appear (already seen)
                assert "First Article" not in result2
                assert "Second Article" in result2

    def test_clean_summary_removes_html(self):
        """Test that HTML tags are removed from summaries."""
        tool = RSSFeedTool(feed_urls=["https://example.com/feed.xml"])

        html_summary = "<p>This is a <b>test</b> with <a href='#'>links</a>.</p>"
        clean = tool._clean_summary(html_summary)

        assert "<" not in clean
        assert ">" not in clean
        assert "This is a test with links." in clean

    def test_clean_summary_truncates_long_text(self):
        """Test that long summaries are truncated."""
        tool = RSSFeedTool(feed_urls=["https://example.com/feed.xml"])

        long_summary = "x" * 600
        clean = tool._clean_summary(long_summary)

        assert len(clean) <= 500
        assert clean.endswith("...")


class TestRSSFeedToolTTL:
    """Tests for RSS Feed tool TTL-based expiry."""

    @patch("src.tools.implementations.rssfeed.feedparser.parse")
    def test_old_format_migration(self, mock_parse):
        """Test that old format (list of IDs) is migrated to new format (dict with timestamps)."""
        mock_feed = MagicMock()
        mock_feed.bozo = False
        mock_feed.feed.get.return_value = "Test Feed"
        mock_feed.entries = [
            MagicMock(
                id="new-article",
                title="New Article",
                link="https://example.com/new",
                summary="Fresh",
                published_parsed=None,
            )
        ]
        mock_parse.return_value = mock_feed

        with tempfile.TemporaryDirectory() as tmpdir:
            data_file = os.path.join(tmpdir, "seen.json")

            # Write old format (list of IDs)
            with open(data_file, "w") as f:
                json.dump({"seen_ids": ["old-article-1", "old-article-2"]}, f)

            tool = RSSFeedTool(
                feed_urls=["https://example.com/feed.xml"],
                data_file=data_file,
            )

            result = tool.execute({})

            # Old articles should still be recognized as seen
            assert "New Article" in result

            # Verify file was migrated to new format
            with open(data_file, "r") as f:
                data = json.load(f)
                # seen_ids should now be a dict with timestamps
                assert isinstance(data["seen_ids"], dict)
                assert "old-article-1" in data["seen_ids"]
                assert "old-article-2" in data["seen_ids"]
                assert "new-article" in data["seen_ids"]

    @patch("src.tools.implementations.rssfeed.feedparser.parse")
    def test_expired_articles_are_pruned(self, mock_parse):
        """Test that articles older than 7 days are pruned and no longer filtered."""
        mock_feed = MagicMock()
        mock_feed.bozo = False
        mock_feed.feed.get.return_value = "Test Feed"
        mock_feed.entries = [
            MagicMock(
                id="expired-article",
                title="Was Expired",
                link="https://example.com/expired",
                summary="Old content",
                published_parsed=None,
            ),
            MagicMock(
                id="recent-article",
                title="Recent Article",
                link="https://example.com/recent",
                summary="Recent content",
                published_parsed=None,
            ),
        ]
        mock_parse.return_value = mock_feed

        with tempfile.TemporaryDirectory() as tmpdir:
            data_file = os.path.join(tmpdir, "seen.json")

            # Write file with one expired and one recent article
            expired_ts = (datetime.now() - timedelta(days=8)).isoformat()
            recent_ts = (datetime.now() - timedelta(days=1)).isoformat()

            with open(data_file, "w") as f:
                json.dump(
                    {
                        "seen_ids": {
                            "expired-article": expired_ts,
                            "recent-article": recent_ts,
                        },
                        "last_updated": datetime.now().isoformat(),
                    },
                    f,
                )

            tool = RSSFeedTool(
                feed_urls=["https://example.com/feed.xml"],
                data_file=data_file,
            )

            result = tool.execute({})

            # Expired article should appear as new (it was pruned)
            assert "Was Expired" in result
            # Recent article should NOT appear (still seen)
            assert "Recent Article" not in result

    @patch("src.tools.implementations.rssfeed.feedparser.parse")
    def test_recent_articles_not_pruned(self, mock_parse):
        """Test that articles within 7 days are preserved."""
        mock_feed = MagicMock()
        mock_feed.bozo = False
        mock_feed.feed.get.return_value = "Test Feed"
        mock_feed.entries = [
            MagicMock(
                id="recent-article",
                title="Recent",
                link="https://example.com/recent",
                summary="Recent",
                published_parsed=None,
            )
        ]
        mock_parse.return_value = mock_feed

        with tempfile.TemporaryDirectory() as tmpdir:
            data_file = os.path.join(tmpdir, "seen.json")

            recent_ts = (datetime.now() - timedelta(days=3)).isoformat()
            with open(data_file, "w") as f:
                json.dump(
                    {"seen_ids": {"recent-article": recent_ts}},
                    f,
                )

            tool = RSSFeedTool(
                feed_urls=["https://example.com/feed.xml"],
                data_file=data_file,
            )

            result = tool.execute({})

            # Should be filtered (still within TTL)
            assert "No new stories found" in result

    @patch("src.tools.implementations.rssfeed.feedparser.parse")
    def test_new_format_saved_with_timestamps(self, mock_parse):
        """Test that newly seen articles are saved with timestamps."""
        mock_feed = MagicMock()
        mock_feed.bozo = False
        mock_feed.feed.get.return_value = "Test Feed"
        mock_feed.entries = [
            MagicMock(
                id="article-1",
                title="Article 1",
                link="https://example.com/1",
                summary="Summary",
                published_parsed=None,
            )
        ]
        mock_parse.return_value = mock_feed

        with tempfile.TemporaryDirectory() as tmpdir:
            data_file = os.path.join(tmpdir, "seen.json")

            tool = RSSFeedTool(
                feed_urls=["https://example.com/feed.xml"],
                data_file=data_file,
            )

            tool.execute({})

            with open(data_file, "r") as f:
                data = json.load(f)
                assert isinstance(data["seen_ids"], dict)
                assert "article-1" in data["seen_ids"]
                # Value should be an ISO timestamp string
                ts = datetime.fromisoformat(data["seen_ids"]["article-1"])
                assert (datetime.now() - ts).total_seconds() < 60


class TestRSSFeedToolFactory:
    """Tests for RSSFeed tool factory integration."""

    def test_create_rssfeed_tool_with_required_params(self):
        """Test creating RSSFeed tool with required parameters."""
        config = {
            "type": "rssfeed",
            "feed_urls": ["https://example.com/feed.xml"],
        }

        tool = create_tool(config)

        assert isinstance(tool, RSSFeedTool)
        assert tool.feed_urls == ["https://example.com/feed.xml"]
        assert tool.data_file == "data/seen_articles.json"  # default
        assert tool.max_stories == 10  # default

    def test_create_rssfeed_tool_with_all_params(self):
        """Test creating RSSFeed tool with all parameters."""
        config = {
            "type": "rssfeed",
            "feed_urls": ["https://feed1.com/rss", "https://feed2.com/rss"],
            "data_file": "custom/seen.json",
            "max_stories": 5,
        }

        tool = create_tool(config)

        assert isinstance(tool, RSSFeedTool)
        assert len(tool.feed_urls) == 2
        assert tool.data_file == "custom/seen.json"
        assert tool.max_stories == 5

    def test_create_rssfeed_tool_missing_feed_urls(self):
        """Test error when feed_urls is missing."""
        config = {"type": "rssfeed"}

        with pytest.raises(ValueError, match="requires 'feed_urls'"):
            create_tool(config)

    def test_create_rssfeed_tool_empty_feed_urls(self):
        """Test error when feed_urls is empty."""
        config = {"type": "rssfeed", "feed_urls": []}

        with pytest.raises(ValueError, match="at least one URL"):
            create_tool(config)

    def test_create_rssfeed_tool_invalid_feed_urls_type(self):
        """Test error when feed_urls is not a list."""
        config = {"type": "rssfeed", "feed_urls": "https://example.com/feed.xml"}

        with pytest.raises(ValueError, match="requires 'feed_urls'"):
            create_tool(config)


def _feed(entries, title="Test Feed"):
    feed = MagicMock()
    feed.bozo = False
    feed.feed.get.return_value = title
    feed.entries = entries
    return feed


def _entry(i, **overrides):
    values = {
        "id": f"article-{i}",
        "title": f"Title {i}",
        "link": f"https://example.com/{i}",
        "summary": "s",
        "published_parsed": (2024, 1, 15, 10, 30, 0, 0, 0, 0),
    }
    values.update(overrides)
    return MagicMock(**values)


class TestRSSFeedToolBounds:
    """Feed fetches, prompt fields, and the seen-ID store are bounded."""

    @patch("src.tools.implementations.rssfeed.feedparser.parse")
    def test_fetch_uses_bounded_helper(self, mock_parse, mock_feed_fetch, tmp_path):
        mock_parse.return_value = _feed([_entry(1)])
        tool = RSSFeedTool(
            feed_urls=["https://example.com/feed.xml"],
            data_file=str(tmp_path / "seen.json"),
        )

        tool.execute({})

        args, kwargs = mock_feed_fetch.call_args
        assert args[0] == "https://example.com/feed.xml"
        assert kwargs["timeout"] <= 10
        assert kwargs["max_bytes"] <= 5 * 1024 * 1024
        assert kwargs["deadline"] is not None
        (stream,), parse_kwargs = mock_parse.call_args
        assert stream.read() == b"<rss/>"  # a stream: bytes would be opened as a path
        assert parse_kwargs["response_headers"] == {
            "content-location": "https://example.com/feed.xml"
        }

    def test_fetch_failure_returns_fixed_message(self, mock_feed_fetch, tmp_path):
        mock_feed_fetch.side_effect = RuntimeError("secret detail http://x?token=abc")
        tool = RSSFeedTool(
            feed_urls=["https://example.com/feed.xml"],
            data_file=str(tmp_path / "seen.json"),
        )

        result = tool.execute({})

        assert "token=abc" not in result
        assert "No new stories found" in result

    @staticmethod
    def _run(tmp_path, configured="https://example.com/blog/feed.xml"):
        tool = RSSFeedTool(feed_urls=[configured], data_file=str(tmp_path / "s.json"))
        return tool.execute({})

    def test_relative_links_resolve_against_feed_url(self, mock_feed_fetch, tmp_path):
        mock_feed_fetch.return_value = FetchedResponse(
            _rss("One|/posts/1"), "https://example.com/blog/feed.xml", {}
        )

        assert "https://example.com/posts/1" in self._run(tmp_path)

    def test_relative_links_resolve_against_final_url(self, mock_feed_fetch, tmp_path):
        # The configured URL redirected to another host and directory.
        mock_feed_fetch.return_value = FetchedResponse(
            _rss("One|posts/1"), "https://new.example.org/news/feed.xml", {}
        )

        result = self._run(tmp_path)

        assert "https://new.example.org/news/posts/1" in result

    def test_base_url_drops_userinfo(self, mock_feed_fetch, tmp_path):
        mock_feed_fetch.return_value = FetchedResponse(
            _rss("One|posts/1"),
            "https://user:pw@feeds.example.com/private/feed.xml",
            {},
        )

        result = self._run(tmp_path)

        assert "https://feeds.example.com/private/posts/1" in result
        assert "pw@" not in result

    def test_untitled_feed_source_omits_url_credentials(
        self, mock_feed_fetch, tmp_path
    ):
        url = "https://user:pw@feeds.example.com/private/SECRETPATH?token=SECRET"
        mock_feed_fetch.return_value = FetchedResponse(
            b'<rss version="2.0"><channel>'
            b"<item><title>One</title><link>https://e.example/1</link></item>"
            b"</channel></rss>",
            url,
            {},
        )

        result = self._run(tmp_path, configured=url)

        assert "feeds.example.com" in result
        for secret in ("pw", "SECRETPATH", "SECRET"):
            assert secret not in result

    def test_content_location_sets_the_base(self, mock_feed_fetch, tmp_path):
        mock_feed_fetch.return_value = FetchedResponse(
            _rss("One|posts/1"),
            "https://example.com/feed.xml",
            {"Content-Location": "/archive/feed.xml"},
        )

        assert "https://example.com/archive/posts/1" in self._run(tmp_path)

    def test_content_type_charset_is_used(self, mock_feed_fetch, tmp_path):
        mock_feed_fetch.return_value = FetchedResponse(
            _rss("Caf\u00e9 news|https://example.com/1", encoding="iso-8859-1"),
            "https://example.com/feed.xml",
            {"Content-Type": "application/rss+xml; charset=iso-8859-1"},
        )

        assert "Caf\u00e9 news" in self._run(tmp_path)

    def test_fetch_failure_log_omits_url_credentials(
        self, mock_feed_fetch, tmp_path, caplog
    ):
        mock_feed_fetch.side_effect = RuntimeError("boom")
        url = "https://user:pw@feeds.example.com/private/SECRETPATH?token=SECRET"

        with caplog.at_level("WARNING"):
            self._run(tmp_path, configured=url)

        assert "feeds.example.com" in caplog.text
        for secret in ("pw", "SECRETPATH", "SECRET"):
            assert secret not in caplog.text

    def test_clean_text_is_linear_on_unclosed_tags(self):
        started = time.monotonic()
        RSSFeedTool._clean_text("<" * 200_000, 200)
        RSSFeedTool._clean_text("<a" * 100_000, 200)

        assert time.monotonic() - started < 1

    def test_clean_text_still_strips_tags(self):
        assert RSSFeedTool._clean_text("<b>Big</b> <a href='x'>news</a>", 200) == (
            "Big news"
        )

    def test_body_naming_a_local_file_is_not_opened(self, mock_feed_fetch, tmp_path):
        local = tmp_path / "local-feed.xml"
        local.write_bytes(_rss("FROM LOCAL DISK|https://example.com/disk"))
        mock_feed_fetch.return_value = FetchedResponse(
            str(local).encode(), "https://example.com/feed.xml", {}
        )

        assert "FROM LOCAL DISK" not in self._run(tmp_path)

    @patch("src.tools.implementations.rssfeed.feedparser.parse")
    def test_title_link_and_source_are_cleaned_and_truncated(
        self, mock_parse, tmp_path
    ):
        mock_parse.return_value = _feed(
            [
                _entry(
                    1,
                    title="<b>Big</b> " + "T" * 1000,
                    link="https://example.com/" + "L" * 2000,
                )
            ],
            title="<i>Src</i> " + "S" * 1000,
        )
        tool = RSSFeedTool(
            feed_urls=["https://example.com/feed.xml"],
            data_file=str(tmp_path / "seen.json"),
        )

        result = tool.execute({})

        assert "<b>" not in result and "<i>" not in result
        title_line = next(l for l in result.splitlines() if l.startswith("[1]"))
        source_line = next(l for l in result.splitlines() if "Source:" in l)
        link_line = next(l for l in result.splitlines() if "Link:" in l)
        assert len(title_line) <= len("[1] ") + 200
        assert len(source_line.strip()) <= len("Source: ") + 200
        assert len(link_line.strip()) <= len("Link: ") + 500

    @patch("src.tools.implementations.rssfeed.feedparser.parse")
    def test_entries_per_feed_are_capped(self, mock_parse, tmp_path):
        mock_parse.return_value = _feed([_entry(i) for i in range(250)])
        data_file = tmp_path / "seen.json"
        tool = RSSFeedTool(
            feed_urls=["https://example.com/feed.xml"],
            data_file=str(data_file),
            max_stories=10,
        )

        tool.execute({})

        seen = json.loads(data_file.read_text())["seen_ids"]
        assert len(seen) == 100

    @patch("src.tools.implementations.rssfeed.feedparser.parse")
    def test_long_ids_are_hashed(self, mock_parse, tmp_path):
        long_id = "x" * 5000
        mock_parse.return_value = _feed([_entry(1, id=long_id)])
        data_file = tmp_path / "seen.json"
        tool = RSSFeedTool(
            feed_urls=["https://example.com/feed.xml"], data_file=str(data_file)
        )

        tool.execute({})
        seen = json.loads(data_file.read_text())["seen_ids"]
        assert long_id not in seen
        assert all(len(key) <= 256 for key in seen)

        # The same entry is recognised as seen on the next run.
        assert "No new stories found" in tool.execute({})

    @patch("src.tools.implementations.rssfeed.feedparser.parse")
    def test_seen_store_is_capped_keeping_newest(self, mock_parse, tmp_path):
        data_file = tmp_path / "seen.json"
        old = (datetime.now() - timedelta(days=1)).isoformat()
        data_file.write_text(
            json.dumps({"seen_ids": {f"old-{i}": old for i in range(5000)}})
        )
        mock_parse.return_value = _feed([_entry(i) for i in range(3)])
        tool = RSSFeedTool(
            feed_urls=["https://example.com/feed.xml"], data_file=str(data_file)
        )

        tool.execute({})

        seen = json.loads(data_file.read_text())["seen_ids"]
        assert len(seen) == 5000
        assert {"article-0", "article-1", "article-2"} <= set(seen)
