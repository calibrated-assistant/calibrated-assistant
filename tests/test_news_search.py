"""Mocked tests for keyless news search (Google News RSS, Bing News RSS, HN Algolia) and topic-language routing."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from calibrated_assistant import web_eyes


SAMPLE_GOOGLE_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <item>
    <title>OpenAI launches new agent runtime - TechCrunch</title>
    <link>https://news.google.com/rss/articles/abc123</link>
    <pubDate>Tue, 29 Dec 2026 14:00:00 GMT</pubDate>
    <source url="https://techcrunch.com">TechCrunch</source>
    <description>Details about the new agent runtime.</description>
  </item>
  <item>
    <title>Old AI agents story from 2024 - OldBlog</title>
    <link>https://news.google.com/rss/articles/old999</link>
    <pubDate>Mon, 01 Jan 2024 10:00:00 GMT</pubDate>
    <source url="https://oldblog.example.com">OldBlog</source>
  </item>
</channel></rss>"""

SAMPLE_BING_RSS = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:News="http://www.bing.com/news"><channel>
  <item>
    <title>Anthropic releases multi-agent safety benchmarks</title>
    <link>https://www.bing.com/news/apiclick.aspx?ref=FexRss&amp;url=https%3A%2F%2Freuters.com%2Ftech%2Fai-agents-2026</link>
    <pubDate>Wed, 30 Dec 2026 09:30:00 GMT</pubDate>
    <News:Source>Reuters</News:Source>
    <description>New benchmarks for autonomous agents.</description>
  </item>
</channel></rss>"""

SAMPLE_HN_JSON = json.dumps({
    "hits": [
        {
            "objectID": "42999111",
            "title": "Show HN: Open-source AI agent benchmark",
            "url": "https://example.org/agent-bench",
            "created_at": "2026-12-28T18:00:00Z",
            "points": 142,
            "num_comments": 55,
        }
    ]
})


def test_parse_google_news_rss():
    hits = web_eyes.parse_google_news_rss(SAMPLE_GOOGLE_RSS, k=5)
    assert len(hits) == 2
    assert hits[0].title == "OpenAI launches new agent runtime"
    assert hits[0].publisher == "TechCrunch"
    assert hits[0].published_at == "2026-12-29"
    assert hits[0].engine == "google_news"


def test_parse_bing_news_rss_unwraps_direct_url():
    hits = web_eyes.parse_bing_news_rss(SAMPLE_BING_RSS, k=5)
    assert len(hits) == 1
    assert hits[0].url == "https://reuters.com/tech/ai-agents-2026"
    assert hits[0].publisher == "Reuters"
    assert hits[0].published_at == "2026-12-30"


def test_parse_hn_algolia():
    hits = web_eyes.parse_hn_algolia(SAMPLE_HN_JSON, k=5)
    assert len(hits) == 1
    assert hits[0].url == "https://example.org/agent-bench"
    assert hits[0].published_at == "2026-12-28"
    assert "142 pts" in hits[0].snippet


def test_search_news_sorts_newest_first_and_queries_topic_language():
    requested_urls: list[str] = []

    def fake_fetcher(url: str, timeout: float = 10.0):
        requested_urls.append(url)
        if "bing.com/news" in url:
            return (200, SAMPLE_BING_RSS)
        if "news.google.com" in url:
            return (200, SAMPLE_GOOGLE_RSS)
        if "hn.algolia.com" in url:
            return (200, SAMPLE_HN_JSON)
        return (404, "")

    today = datetime(2026, 12, 31, tzinfo=timezone.utc)
    hits = web_eyes.search_news("آخر أخبار الذكاء الاصطناعي في اليابان", lang="ar", k=6, fetcher=fake_fetcher, today=today)
    assert len(hits) >= 3
    # Fresh 2026 items come before the 2024 item, newest first
    assert hits[0].published_at == "2026-12-30"
    assert hits[1].published_at == "2026-12-29"
    assert hits[2].published_at == "2026-12-28"
    # Should have queried EN, AR, and Japanese (topic language) Google News RSS
    assert any("hl=en-US" in u for u in requested_urls)
    assert any("hl=ar" in u for u in requested_urls)
    assert any("hl=ja" in u for u in requested_urls)


def test_detect_topic_language():
    assert web_eyes.detect_topic_language("أخبار التكنولوجيا في ألمانيا") == "de"
    assert web_eyes.detect_topic_language("חדשות בינה מלאכותית") == "he"
    assert web_eyes.detect_topic_language("latest news about AI agents") == ""


def test_search_web_uses_news_when_ddg_returns_202():
    def fake_fetcher(url: str, timeout: float = 10.0):
        if "duckduckgo.com" in url:
            return (202, "<html>challenge</html>")
        if "bing.com/news" in url:
            return (200, SAMPLE_BING_RSS)
        if "news.google.com" in url:
            return (200, SAMPLE_GOOGLE_RSS)
        if "hn.algolia.com" in url:
            return (200, SAMPLE_HN_JSON)
        return (404, "")

    hits = web_eyes.search_web("آخر أخبار AI agents", lang="ar", k=5, fetcher=fake_fetcher, wiki_fetcher=None)
    assert any(h.engine in ("bing_news", "google_news", "hn_algolia") for h in hits)
    assert any(h.url == "https://reuters.com/tech/ai-agents-2026" for h in hits)
