"""📰 Mizan news: the latest PUBLIC news about Mizan from qants.fyi, read-only.

* Only https://qants.fyi (or a subdomain) is ever fetched: a GET with no cookies, no token, no API key.
  Nothing is sent to Mizan, and the Mizan client is not used.
* Source: OTHMAN_MIZAN_NEWS_URL (must be on qants.fyi), else the first of NEWS_URLS that answers.
* Formats: a JSON list (or {"items": [...]}) of {date, title, url}; RSS or Atom; or an HTML page (headings).
* If the site has no news page yet, the owner is told so plainly, with the site link. Nothing is made up.
"""
from __future__ import annotations

import html
import json
import os
import re
from urllib.parse import urljoin, urlsplit

import httpx

SITE = "https://qants.fyi"
NEWS_URLS = ("https://qants.fyi/news.json", "https://qants.fyi/changelog", "https://qants.fyi/news",
             "https://qants.fyi/updates")
MAX_BYTES = 512 * 1024
MAX_ITEMS = 5


class NewsError(RuntimeError):
    pass


def allowed(url: str) -> bool:
    p = urlsplit(url or "")
    host = (p.hostname or "").lower()
    return p.scheme == "https" and (host == "qants.fyi" or host.endswith(".qants.fyi")) and not p.username


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def parse(body: str, base: str) -> list[dict]:
    """[{date, title, url}] from JSON, RSS/Atom or HTML. Empty when nothing looks like news."""
    text = (body or "").lstrip()
    if text[:1] in "[{":
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        items = data.get("items") if isinstance(data, dict) else data
        if isinstance(items, list):
            out = []
            for it in items:
                if isinstance(it, dict) and str(it.get("title") or "").strip():
                    url = str(it.get("url") or it.get("link") or "")
                    out.append({"date": str(it.get("date") or it.get("date_published") or "")[:10],
                                "title": _clean(str(it["title"]))[:200],
                                "url": urljoin(base, url) if url else base})
            return out[:MAX_ITEMS]
    if "<rss" in text[:400] or "<feed" in text[:400]:
        out = []
        for block in re.findall(r"<(?:item|entry)\b.*?</(?:item|entry)>", text, re.S | re.I)[:MAX_ITEMS]:
            title = _clean((re.search(r"<title[^>]*>(.*?)</title>", block, re.S | re.I) or [None, ""])[1])
            link = re.search(r"<link[^>]*href=\"([^\"]+)\"", block) or re.search(r"<link>(.*?)</link>", block, re.S)
            date = re.search(r"<(?:pubDate|updated|published)>(.*?)</", block, re.S)
            if title:
                out.append({"date": _clean(date.group(1))[:16] if date else "", "title": title[:200],
                            "url": urljoin(base, _clean(link.group(1))) if link else base})
        return out
    out = []
    for m in re.finditer(r"<h[23][^>]*>(.*?)</h[23]>", text, re.S | re.I):
        title = _clean(m.group(1))
        if not title:
            continue
        tail = text[m.end():m.end() + 400]
        d = re.search(r"(20\d\d-\d\d-\d\d)", _clean(tail)) or re.search(r"(20\d\d-\d\d-\d\d)", title)
        out.append({"date": d.group(1) if d else "", "title": title[:200], "url": base})
        if len(out) >= MAX_ITEMS:
            break
    return out


def fetch(env=None, *, transport=None) -> tuple[str, list[dict]]:
    """(source url, items). Raises NewsError when no news page answers. GET only, qants.fyi only, no credentials."""
    env = os.environ if env is None else env
    custom = str(env.get("OTHMAN_MIZAN_NEWS_URL") or "").strip()
    if custom and not allowed(custom):
        raise NewsError("OTHMAN_MIZAN_NEWS_URL must be an https address on qants.fyi")
    urls = (custom,) if custom else NEWS_URLS
    with httpx.Client(timeout=10.0, follow_redirects=False, transport=transport,
                      headers={"User-Agent": "Othman-news-reader/1 (read-only)"}) as http:
        for url in urls:
            try:
                r = http.get(url)
            except httpx.HTTPError:
                continue
            if r.status_code in (301, 302, 303, 307, 308):
                nxt = urljoin(url, r.headers.get("location", ""))
                if not allowed(nxt):
                    continue
                try:
                    r = http.get(nxt)
                except httpx.HTTPError:
                    continue
                url = nxt
            if r.status_code != 200 or len(r.content) > MAX_BYTES:
                continue
            items = parse(r.text, url)
            if items:
                return url, items
    raise NewsError("no news page")


def news_text(lang: str = "ar", env=None, *, transport=None) -> str:
    ar = lang == "ar"
    try:
        url, items = fetch(env, transport=transport)
    except NewsError:
        return ("📰 أخبار ميزان\nلسا ما في صفحة أخبار عامة على qants.fyi أقرا منها، فما عندي أخبار أعطيك إياها.\n"
                f"المصدر: {SITE}" if ar else
                f"📰 Mizan news\nqants.fyi has no public news page yet, so there is nothing to show.\nSource: {SITE}")
    lines = ["📰 آخر أخبار ميزان:" if ar else "📰 Latest Mizan news:"]
    for it in items:
        lines.append((f"{it['date']}: " if it["date"] else "") + it["title"])
    lines.append(("المصدر: " if ar else "Source: ") + url)
    return "\n".join(lines)
