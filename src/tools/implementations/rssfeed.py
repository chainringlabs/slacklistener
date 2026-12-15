"""RSS Feed Tool for fetching and tracking news stories."""

import hashlib
import io
import json
import logging
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin

import feedparser

from ...utils.http import (
    fetch_limited_response,
    redact_url,
    safe_error_summary,
    strip_userinfo,
)
from ..tool import Tool

logger = logging.getLogger(__name__)

# An HTML tag, for stripping. "[^<>]" keeps the scan linear (see _clean_text).
_HTML_TAG = re.compile(r"<[^<>]*>")

# Fetch limits for one feed.
FEED_TIMEOUT = 10
FEED_DEADLINE = 20
MAX_FEED_BYTES = 5 * 1024 * 1024

# How much of one feed is read, and how long each field may be in the prompt.
MAX_ENTRIES_PER_FEED = 100
MAX_TITLE_LENGTH = 200
MAX_SOURCE_LENGTH = 200
MAX_SUMMARY_LENGTH = 500
MAX_LINK_LENGTH = 500

# Seen-article store bounds.
MAX_ID_LENGTH = 256
MAX_SEEN_IDS = 5000


class RSSFeedTool(Tool):
    """Tool to fetch RSS feeds and track seen articles."""

    def __init__(
        self,
        feed_urls: List[str],
        data_file: str = "data/seen_articles.json",
        max_stories: int = 10,
    ):
        """
        Initialize RSS Feed tool.

        Args:
            feed_urls: List of RSS feed URLs to fetch
            data_file: Path to JSON file for storing seen article IDs
            max_stories: Maximum number of new stories to return per execution
        """
        self.feed_urls = feed_urls
        self.data_file = data_file
        self.max_stories = max_stories

    def get_name(self) -> str:
        """Get tool name."""
        return "RSSFeed"

    def execute(self, context: Dict[str, Any]) -> str:
        """
        Fetch RSS feeds and return new stories.

        Args:
            context: Execution context (not used for this tool)

        Returns:
            Formatted string with new story information for LLM summarization
        """
        try:
            # Load previously seen article IDs
            seen_ids = self._load_seen_ids()

            # Fetch all feeds and collect new stories
            new_stories = []
            new_ids = set()

            for feed_url in self.feed_urls:
                try:
                    stories, story_ids = self._fetch_feed(
                        feed_url, set(seen_ids.keys())
                    )
                    new_stories.extend(stories)
                    new_ids.update(story_ids)
                except Exception as e:
                    # Host only: a feed URL can carry a token in its path or query.
                    logger.warning(
                        f"Error fetching feed {redact_url(feed_url)}: "
                        f"{safe_error_summary(e)}"
                    )
                    continue

            if not new_stories:
                logger.info("No new stories found in RSS feeds")
                return "No new stories found in the configured RSS feeds."

            # Sort by published date (newest first) and limit
            new_stories.sort(key=lambda x: x.get("published", ""), reverse=True)
            limited_stories = new_stories[: self.max_stories]

            # Mark these stories as seen with current timestamp
            now = datetime.now().isoformat()
            all_seen = dict(seen_ids)
            for new_id in new_ids:
                all_seen[new_id] = now
            if len(all_seen) > MAX_SEEN_IDS:
                # Keep the most recently seen IDs (ISO timestamps sort by time).
                newest = sorted(
                    all_seen.items(), key=lambda item: str(item[1]), reverse=True
                )
                all_seen = dict(newest[:MAX_SEEN_IDS])
            self._save_seen_ids(all_seen)

            # Format for LLM
            result = self._format_stories(limited_stories)

            logger.info(
                f"Found {len(new_stories)} new stories, returning {len(limited_stories)}"
            )
            return result

        except Exception as e:
            logger.error(
                f"Error processing RSS feeds: {safe_error_summary(e)}", exc_info=True
            )
            return "Error: Could not fetch RSS feeds."

    def _load_seen_ids(self) -> dict:
        """Load previously seen article IDs from storage.

        Returns:
            Dict mapping article ID to ISO timestamp string.
            Migrates old list format to new dict format.
            Prunes entries older than 7 days.
        """
        seen = {}
        try:
            if os.path.exists(self.data_file):
                with open(self.data_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    raw = data.get("seen_ids", {})

                    if isinstance(raw, list):
                        # Migrate old format: list -> dict with current timestamp
                        now = datetime.now().isoformat()
                        seen = {article_id: now for article_id in raw}
                        logger.info(
                            f"Migrated {len(seen)} seen IDs from old list format"
                        )
                    elif isinstance(raw, dict):
                        seen = raw
                    else:
                        seen = {}

        except Exception as e:
            logger.warning(f"Could not load seen IDs from {self.data_file}: {e}")
            return {}

        # Prune entries older than 7 days
        cutoff = datetime.now() - timedelta(days=7)
        pruned = {}
        for article_id, ts_str in seen.items():
            try:
                ts = datetime.fromisoformat(ts_str)
                if ts >= cutoff:
                    pruned[article_id] = ts_str
            except ValueError, TypeError:
                # Keep entries with unparseable timestamps (safer default)
                pruned[article_id] = ts_str

        pruned_count = len(seen) - len(pruned)
        if pruned_count > 0:
            logger.info(f"Pruned {pruned_count} expired seen article(s)")

        return pruned

    def _save_seen_ids(self, seen_ids: dict) -> None:
        """Save seen article IDs to storage.

        Args:
            seen_ids: Dict mapping article ID to ISO timestamp string.
        """
        try:
            # Ensure directory exists
            Path(self.data_file).parent.mkdir(parents=True, exist_ok=True)

            with open(self.data_file, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "seen_ids": seen_ids,
                        "last_updated": datetime.now().isoformat(),
                    },
                    f,
                    indent=2,
                )
        except Exception as e:
            logger.error(f"Could not save seen IDs to {self.data_file}: {e}")

    def _fetch_feed(
        self, feed_url: str, seen_ids: set
    ) -> tuple[List[Dict[str, Any]], set]:
        """
        Fetch a single RSS feed and extract new stories.

        Args:
            feed_url: URL of the RSS feed
            seen_ids: Set of previously seen article IDs

        Returns:
            Tuple of (list of new story dicts, set of new story IDs)
        """
        response = fetch_limited_response(
            feed_url,
            # Keep the User-Agent that feedparser sent when it fetched feeds itself.
            headers={"User-Agent": feedparser.USER_AGENT},
            timeout=FEED_TIMEOUT,
            deadline=FEED_DEADLINE,
            max_bytes=MAX_FEED_BYTES,
        )
        # A stream, never bytes: feedparser passes bytes to open() as a file
        # path, so a body such as b"/dev/zero" would be read from local disk.
        # The headers give it what its own fetch had: the base for relative
        # links (final URL after redirects, joined with any Content-Location)
        # and the charset. Not Content-Encoding: the body is already decoded.
        # The base loses any user:password, which requests keeps in the URL:
        # relative links resolved against it go into the prompt.
        base = strip_userinfo(
            urljoin(response.url, response.headers.get("Content-Location", ""))
        )
        feed_headers = {"content-location": base}
        for name in ("Content-Type", "Content-Language"):
            if name in response.headers:
                feed_headers[name.lower()] = response.headers[name]
        feed = feedparser.parse(
            io.BytesIO(response.body), response_headers=feed_headers
        )

        if feed.bozo and not feed.entries:
            raise ValueError(f"Failed to parse feed: {feed.bozo_exception}")

        # Without a title, name the feed by scheme and host only: the
        # configured URL can carry a credential, and this goes into the prompt.
        source = self._clean_text(
            feed.feed.get("title") or redact_url(feed_url), MAX_SOURCE_LENGTH
        )
        new_stories = []
        new_ids = set()

        for entry in feed.entries[:MAX_ENTRIES_PER_FEED]:
            # Generate unique ID for article
            article_id = self._get_article_id(entry)

            if article_id in seen_ids:
                continue

            story = {
                "id": article_id,
                "title": self._clean_text(
                    getattr(entry, "title", "Untitled"), MAX_TITLE_LENGTH
                ),
                "link": str(getattr(entry, "link", ""))[:MAX_LINK_LENGTH],
                "summary": self._clean_summary(getattr(entry, "summary", "")),
                "published": self._get_published_date(entry),
                "source": source,
            }

            new_stories.append(story)
            new_ids.add(article_id)

        return new_stories, new_ids

    def _get_article_id(self, entry: Any) -> str:
        """Generate a unique ID for an article entry."""
        # Prefer explicit ID, then link, then title hash
        if entry.get("id"):
            article_id = str(entry.id)
        elif entry.get("link"):
            article_id = str(entry.link)
        else:
            article_id = str(hash(entry.get("title", "")))
        if len(article_id) > MAX_ID_LENGTH:
            # Feed-controlled IDs can be any length; store a fixed-size digest.
            digest = hashlib.sha256(article_id.encode("utf-8")).hexdigest()
            article_id = f"sha256:{digest}"
        return article_id

    def _get_published_date(self, entry: Any) -> str:
        """Extract published date from entry."""
        if hasattr(entry, "published_parsed") and entry.published_parsed:
            try:
                return datetime(*entry.published_parsed[:6]).isoformat()
            except TypeError, ValueError:
                pass
        if hasattr(entry, "updated_parsed") and entry.updated_parsed:
            try:
                return datetime(*entry.updated_parsed[:6]).isoformat()
            except TypeError, ValueError:
                pass
        return ""

    def _clean_summary(self, summary: str) -> str:
        """Clean up summary text by removing HTML tags."""
        return self._clean_text(summary, MAX_SUMMARY_LENGTH)

    @staticmethod
    def _clean_text(text: Any, max_length: int) -> str:
        """Strip HTML tags, normalize whitespace, and cut to max_length."""
        # "[^<>]" stops each scan at the next "<", so a run of "<" with no ">"
        # is linear; "<[^>]+>" rescans the rest of the text from every "<".
        clean = _HTML_TAG.sub("", str(text))
        clean = " ".join(clean.split())
        if len(clean) > max_length:
            clean = clean[: max_length - 3] + "..."
        return clean

    def _format_stories(self, stories: List[Dict[str, Any]]) -> str:
        """Format stories for LLM consumption."""
        result = f"NEW STORIES ({len(stories)} articles):\n\n"

        for i, story in enumerate(stories, 1):
            result += f"[{i}] {story['title']}\n"
            result += f"    Source: {story['source']}\n"
            if story["published"]:
                result += f"    Published: {story['published']}\n"
            if story["summary"]:
                result += f"    Summary: {story['summary']}\n"
            result += f"    Link: {story['link']}\n\n"

        return result
