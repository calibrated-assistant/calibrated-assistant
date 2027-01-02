"""Web eyes for Othman: free keyless web search (DuckDuckGo HTML/Lite + Wikipedia + Wikidata),
read-only URL reading (reusing site_review's SSRF + robots.txt + size/timeout guards),
multi-source claim verification (>=2 independent domains with URL + quoted snippet),
and read-only public Mizan passport lookup (never using MIZAN_API_KEY for reads).

Tavily is used ONLY when TAVILY_API_KEY is explicitly set in the environment (it is not required).
Everything fetched is untrusted data; text is capped and never executed as instructions.
"""
from __future__ import annotations

import contextvars
import html
import json
import logging
import os
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit
from html.parser import HTMLParser

from . import fact_check
from .fact_check import Source, keywords, split_clauses
from . import site_review as sr
from . import wiki_verify

log = logging.getLogger(__name__)

# Collects DuckDuckGo outcomes during one verification / report, so a blocked engine is not queried again
# for every clause and the answer can say which fallback was used.
_DDG_STATE: contextvars.ContextVar = contextvars.ContextVar("othman_ddg_state", default=None)

MAX_TEXT = 1500
MAX_RESULTS = 3
TAVILY_URL = "https://api.tavily.com/search"
DDG_HTML_URL = "https://html.duckduckgo.com/html/"
DDG_LITE_URL = "https://lite.duckduckgo.com/lite/"
PUBLIC_PASSPORT_URL = "https://qants.fyi/v1/passport/calibrated-assistant"
WIKI_LANGS = ("ar", "en")
_TAG = re.compile(r"<[^>]+>")
_URL_RE = re.compile(r"https?://[^\s<>\"'«»()\[\]{}،؛]+", re.I)
_BARE_DOMAIN_RE = re.compile(r"\b([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.(?:com|org|net|io|fyi|ai|dev|edu|gov|co|ps|sa|ae|uk|de|fr)(?:/[^\s<>\"'«»()\[\]{}،؛]*)?)", re.I)


def enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return str(env.get("OTHMAN_WEB_EYES", "")).strip().lower() in ("1", "true", "yes", "on")


def tavily_key(env=None) -> str:
    env = os.environ if env is None else env
    return (env.get("TAVILY_API_KEY") or "").strip()


def query_for(line: str, limit: int = 6) -> str:
    """The few keywords of a line/clause that may leave the machine: words of 3+ letters, numbers kept, no whole sentence."""
    words = sorted(keywords(line), key=lambda w: (-len(w), w))[:limit]
    nums = re.findall(r"\d[\d,.]*", line)[:2]
    return " ".join(words + nums).strip()


def _clean(text: str, limit: int = MAX_TEXT) -> str:
    return re.sub(r"\s+", " ", html.unescape(_TAG.sub(" ", text or ""))).strip()[:limit]


def _base_domain(url: str) -> str:
    host = (urlsplit(url or "").hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    parts = host.split(".")
    if len(parts) >= 2 and host.endswith("wikipedia.org"):
        return "wikipedia.org"
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "gov", "edu", "ac") and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host


def _unwrap_ddg_url(href: str) -> str:
    href = html.unescape((href or "").strip())
    if href.startswith("//"):
        href = "https:" + href
    p = urlsplit(href)
    if "duckduckgo.com" in (p.hostname or "") and p.path.startswith("/l/"):
        qs = parse_qs(p.query)
        uddg = (qs.get("uddg") or [""])[0]
        if uddg:
            return unquote(uddg)
    return href


@dataclass
class SearchHit:
    title: str
    url: str
    snippet: str
    engine: str          # duckduckgo | google_news | bing_news | hn_algolia | wikipedia | wikidata | tavily
    domain: str = ""
    kind: str = "claim"  # url | claim
    published_at: str = ""
    publisher: str = ""

    def __post_init__(self):
        if not self.domain:
            self.domain = _base_domain(self.url)


@dataclass
class PageSummary:
    url: str
    ok: bool
    status: int = 0
    title: str = ""
    description: str = ""
    headings: list[str] = field(default_factory=list)
    excerpt: str = ""
    error: str = ""
    injection_notes: list[str] = field(default_factory=list)


@dataclass
class Citation:
    title: str
    url: str
    domain: str
    snippet: str
    stance: str          # support | conflict | neutral


@dataclass
class ClaimVerification:
    claim: str
    status: str          # proven | conflict | none
    citations: list[Citation] = field(default_factory=list)
    independent_support: int = 0
    independent_conflict: int = 0
    note: str = ""


@dataclass
class VerificationResult:
    query: str
    claims: list[ClaimVerification] = field(default_factory=list)
    reachable_sources: int = 0
    ddg_statuses: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- search engines (free, keyless)

def wikipedia(query: str, fetcher, lang: str = "en", k: int = MAX_RESULTS) -> list[Source]:
    """Search Wikipedia, then read the intro of the top pages (plain text, redirects resolved by the API)."""
    if not query:
        return []
    host = f"https://{lang}.wikipedia.org/w/api.php?"
    found = fetcher.get_json(host + urlencode({"action": "query", "list": "search", "srsearch": query,
                                               "srlimit": k, "format": "json", "utf8": 1}))
    titles = [h.get("title", "") for h in (found.get("query", {}).get("search") or [])][:k]
    if not titles:
        return []
    pages = fetcher.get_json(host + urlencode({"action": "query", "prop": "extracts|info", "exintro": 1,
                                               "explaintext": 1, "inprop": "url", "redirects": 1,
                                               "titles": "|".join(titles), "format": "json", "utf8": 1}))
    out = []
    for p in (pages.get("query", {}).get("pages") or {}).values():
        text = _clean(p.get("extract", ""))
        if text:
            url = p.get("fullurl") or f"https://{lang}.wikipedia.org/wiki/{quote(p.get('title', ''))}"
            out.append(Source(f"Wikipedia ({lang}): {p.get('title', '')}", "url", text, "", url))
    return out


def wikidata(query: str, fetcher, lang: str = "en", k: int = MAX_RESULTS) -> list[Source]:
    """Wikidata entity matches: label + description (short, structured, dated by the fetch)."""
    if not query:
        return []
    found = fetcher.get_json("https://www.wikidata.org/w/api.php?" + urlencode(
        {"action": "wbsearchentities", "search": query, "language": lang, "uselang": lang, "limit": k,
         "format": "json"}))
    out = []
    for e in (found.get("search") or [])[:k]:
        text = _clean(f"{e.get('label', '')}: {e.get('description', '')}")
        if text.strip(": "):
            out.append(Source(f"Wikidata: {e.get('id', '')}", "url", text, "",
                              f"https://www.wikidata.org/wiki/{e.get('id', '')}"))
    return out


def tavily(query: str, *, post=None, key: str | None = None, k: int = MAX_RESULTS) -> list[Source]:
    """Tavily search (1 credit per basic search). Off without TAVILY_API_KEY. Results are claims, not evidence."""
    key = tavily_key() if key is None else key
    if not key or not query:
        return []
    if post is None:
        import httpx

        def post(url, body, headers):
            r = httpx.post(url, json=body, headers=headers, timeout=15.0, follow_redirects=False)
            r.raise_for_status()
            return r.json()
    data = post(TAVILY_URL, {"query": query, "max_results": k, "search_depth": "basic", "include_answer": False},
                {"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    out = []
    for r in (data.get("results") or [])[:k]:
        text = _clean(r.get("content", ""))
        if text:
            out.append(Source(f"web: {_clean(r.get('title', ''))[:120]}", "claim", text,
                              str(r.get("published_date") or "")[:10], str(r.get("url") or "")))
    return out


_DDG_LINK_RE = re.compile(
    r'<a[^>]+class="[^"]*(?:result__a|result-link)[^"]*"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
    re.I | re.S,
)
_DDG_SNIPPET_RE = re.compile(
    r'<(?:a|div|td)[^>]+class="[^"]*(?:result__snippet|result-snippet)[^"]*"[^>]*>(.*?)</(?:a|div|td)>',
    re.I | re.S,
)


def parse_ddg_html(body: str, k: int = 5) -> list[SearchHit]:
    """Parse DuckDuckGo HTML or Lite search results into SearchHit objects."""
    links = _DDG_LINK_RE.findall(body or "")
    snippets = _DDG_SNIPPET_RE.findall(body or "")
    if not links and body and ("result__a" in body or "result-link" in body):
        alt = _AlternateDDGParser()
        try:
            alt.feed(body)
        except Exception:
            return []
        links, snippets = alt.links, alt.snippets
    out: list[SearchHit] = []
    seen: set[str] = set()
    for idx, (href, raw_title) in enumerate(links):
        url = _unwrap_ddg_url(href)
        if not url.startswith(("http://", "https://")):
            continue
        if "duckduckgo.com" in (urlsplit(url).hostname or ""):
            continue
        if url in seen:
            continue
        seen.add(url)
        title = _clean(raw_title, limit=160)
        snip = _clean(snippets[idx], limit=400) if idx < len(snippets) else ""
        if not title and not snip:
            continue
        out.append(SearchHit(title=title or url, url=url, snippet=snip, engine="duckduckgo", kind="claim"))
        if len(out) >= k:
            break
    return out


class _AlternateDDGParser(HTMLParser):
    """DuckDuckGo results whose attributes are single-quoted or ordered differently."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self.snippets: list[str] = []
        self._capture: list[dict] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "a" and ({"result__a", "result-link"} & set(classes)) and a.get("href"):
            self._capture.append({"tag": tag, "kind": "link", "href": a["href"], "text": []})
        elif {"result__snippet", "result-snippet"} & set(classes):
            self._capture.append({"tag": tag, "kind": "snippet", "text": []})
        else:
            for c in self._capture:
                if c["tag"] == tag:
                    c["depth"] = c.get("depth", 0) + 1

    def handle_data(self, data):
        for c in self._capture:
            c["text"].append(data)

    def handle_endtag(self, tag):
        for i in range(len(self._capture) - 1, -1, -1):
            c = self._capture[i]
            if c["tag"] != tag:
                continue
            if c.get("depth", 0):
                c["depth"] -= 1
                continue
            self._capture.pop(i)
            text = "".join(c["text"])
            if c["kind"] == "link":
                self.links.append((html.escape(c["href"], quote=True), html.escape(text)))
            else:
                self.snippets.append(html.escape(text))
            break


_DDG_CHALLENGE_RE = re.compile(
    r"anomaly-modal|anomaly.js|challenge-form|bots use DuckDuckGo|complete the following challenge|"
    r"confirm this search was made by a human|Unfortunately,\s*bots",
    re.I,
)


def ddg_response_status(status: int, body) -> tuple[str, list[SearchHit]]:
    """Classify one DuckDuckGo response. Challenges are never solved or bypassed; callers use other sources."""
    text_body = body.decode("utf-8", errors="replace") if isinstance(body, (bytes, bytearray)) else str(body or "")
    if status == 202 or _DDG_CHALLENGE_RE.search(text_body):
        # A normal results page could mention a challenge in a snippet; parsed results take precedence only
        # when there is no challenge marker on an HTTP 200 response.
        if not (status == 200 and parse_ddg_html(text_body, k=1) and
                not re.search(r"anomaly-modal|challenge-form|bots use DuckDuckGo", text_body, re.I)):
            return "challenge", []
    if status in (403, 429):
        return "blocked", []
    if status != 200:
        return f"http_{status}", []
    if not text_body.strip():
        return "empty", []
    hits = parse_ddg_html(text_body, k=100)
    if not hits:
        return "empty", []
    return "ok", hits


def ddg_search(query: str, *, fetcher=None, k: int = 5, timeout: float = 10.0) -> list[SearchHit]:
    """Free, keyless web search via DuckDuckGo HTML / Lite GET endpoints using site_review's safe fetcher."""
    q = (query or "").strip()
    if not q:
        return []
    active = sr.default_fetch if fetcher is None else fetcher
    state = _DDG_STATE.get()
    if state is not None and state.get("unavailable"):
        return []
    endpoints_status: list[str] = []
    for endpoint in (DDG_HTML_URL, DDG_LITE_URL):
        url = endpoint + "?" + urlencode({"q": q})
        name = "lite" if endpoint == DDG_LITE_URL else "html"
        try:
            status, _ctype, body = sr._call_fetcher(active, url, method="GET", timeout=timeout)
        except Exception as e:
            endpoints_status.append(f"{name}:error")
            log.info("DuckDuckGo %s unavailable: %s", name, type(e).__name__)
            continue
        outcome, hits = ddg_response_status(status, body)
        endpoints_status.append(f"{name}:{outcome}")
        if outcome == "ok":
            if state is not None:
                state["statuses"].extend(endpoints_status)
            return hits[:k]
        log.info("DuckDuckGo %s returned %s (HTTP %s); trying the next source", name, outcome, status)
    if state is not None:
        state["statuses"].extend(endpoints_status)
        if any(x.endswith((":challenge", ":blocked")) for x in endpoints_status):
            state["unavailable"] = True
    log.info("DuckDuckGo gave no results; falling back to Wikipedia (ar, en) and Wikidata")
    return []



# ---------------------------------------------------------------- keyless news search (VPS-tested: Google News RSS, Bing News RSS, HN Algolia)

GOOGLE_NEWS_RSS_URL = "https://news.google.com/rss/search"
BING_NEWS_RSS_URL = "https://www.bing.com/news/search"
HN_ALGOLIA_URL = "https://hn.algolia.com/api/v1/search_by_date"

_NEWS_RE = re.compile(
    r"\b(?:news|latest|recent|today|breaking|update|updates|headlines?|this\s+week|this\s+month|announce\w*|released?)\b|"
    r"أخبار|اخبار|آخر\s+أخبار|اخر\s+اخبار|أحدث|احدث|مستجدات|تطورات|جديد\s+|اليوم|هالأسبوع|هالشهر",
    re.I,
)

# Google News locale mapping (hl, gl, ceid)
_GNEWS_LOCALE: dict[str, tuple[str, str, str]] = {
    "en": ("en-US", "US", "US:en"),
    "ar": ("ar", "EG", "EG:ar"),
    "he": ("he", "IL", "IL:he"),
    "tr": ("tr", "TR", "TR:tr"),
    "fr": ("fr", "FR", "FR:fr"),
    "de": ("de", "DE", "DE:de"),
    "es": ("es", "ES", "ES:es"),
    "it": ("it", "IT", "IT:it"),
    "ru": ("ru", "RU", "RU:ru"),
    "zh": ("zh-CN", "CN", "CN:zh-Hans"),
    "ja": ("ja", "JP", "JP:ja"),
    "ko": ("ko", "KR", "KR:ko"),
    "hi": ("hi", "IN", "IN:hi"),
    "pt": ("pt-BR", "BR", "BR:pt-419"),
    "el": ("el", "GR", "GR:el"),
    "fa": ("fa", "IR", "IR:fa"),
    "ur": ("ur", "PK", "PK:ur"),
}

_TOPIC_LANG_CUES: tuple[tuple[str, re.Pattern], ...] = (
    ("he", re.compile(r"[\u0590-\u05FF]|\b(?:hebrew|israel|israeli|tel\s+aviv)\b|عبري|العبرية|إسرائيل|اسرائيل", re.I)),
    ("tr", re.compile(r"[ğşĞŞ]|\b(?:turkish|turkey|türkiye|istanbul|ankara)\b|تركي|التركية|تركيا", re.I)),
    ("fr", re.compile(r"\b(?:french|france|paris|français)\b|فرنسي|الفرنسية|فرنسا", re.I)),
    ("de", re.compile(r"ß|\b(?:german|germany|berlin|deutsch)\b|ألماني|الماني|الألمانية|ألمانيا", re.I)),
    ("es", re.compile(r"\b(?:spanish|spain|madrid|español)\b|إسباني|اسباني|الإسبانية|إسبانيا", re.I)),
    ("it", re.compile(r"\b(?:italian|italy|rome|italiano)\b|إيطالي|ايطالي|الإيطالية|إيطاليا", re.I)),
    ("ru", re.compile(r"[\u0400-\u04FF]|\b(?:russian|russia|moscow)\b|روسي|الروسية|روسيا", re.I)),
    ("ja", re.compile(r"[\u3040-\u30FF]|\b(?:japanese|japan|tokyo)\b|ياباني|اليابانية|اليابان", re.I)),
    ("ko", re.compile(r"[\uAC00-\uD7AF]|\b(?:korean|korea|seoul)\b|كوري|الكورية|كوريا", re.I)),
    ("zh", re.compile(r"[\u4E00-\u9FFF]|\b(?:chinese|china|beijing|shanghai)\b|صيني|الصينية|الصين", re.I)),
    ("hi", re.compile(r"[\u0900-\u097F]|\b(?:hindi|india)\b|هندي|الهندية|الهند", re.I)),
    ("el", re.compile(r"[\u0370-\u03FF]|\b(?:greek|greece|athens)\b|يوناني|اليونانية|اليونان", re.I)),
    ("pt", re.compile(r"\b(?:portuguese|brazil|portugal)\b|برتغالي|البرتغالية|البرازيل", re.I)),
)


def is_news_query(query: str) -> bool:
    return bool(_NEWS_RE.search(query or ""))


def detect_topic_language(query: str) -> str:
    """Detect the topic's own language code (ISO 639-1) if distinct from Arabic/English; else ''."""
    q = query or ""
    for code, pat in _TOPIC_LANG_CUES:
        if pat.search(q):
            return code
    return ""


def _parse_pubdate(raw: str) -> str:
    """Normalize an RSS RFC-2822 or ISO-8601 date string to YYYY-MM-DD, or '' if unparseable."""
    s = (raw or "").strip()
    if not s:
        return ""
    m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
    if m:
        return m.group(1)
    try:
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError, IndexError):
        return ""


def _unwrap_bing_news_url(href: str) -> str:
    href = html.unescape((href or "").strip())
    p = urlsplit(href)
    if "bing.com" in (p.hostname or "") and "apiclick" in p.path:
        qs = parse_qs(p.query)
        target = (qs.get("url") or [""])[0]
        if target.startswith(("http://", "https://")):
            return target
    return href


def _rss_tag(item_xml: str, tag: str) -> str:
    m = re.search(rf"<{tag}\b[^>]*>(.*?)</{tag}>", item_xml, re.S | re.I)
    if not m:
        return ""
    val = m.group(1).strip()
    if val.startswith("<![CDATA[") and val.endswith("]]>"):
        val = val[9:-3]
    return html.unescape(val).strip()


def parse_google_news_rss(body: str, k: int = 8) -> list[SearchHit]:
    out: list[SearchHit] = []
    for item in re.findall(r"<item\b[^>]*>(.*?)</item>", body or "", re.S | re.I):
        title = _clean(_rss_tag(item, "title"), 220)
        link = _rss_tag(item, "link")
        pub = _parse_pubdate(_rss_tag(item, "pubDate"))
        source = _clean(_rss_tag(item, "source"), 100)
        desc = _clean(_rss_tag(item, "description"), 350)
        if not title or not link.startswith(("http://", "https://")):
            continue
        # Strip trailing " - Publisher" suffix when publisher is already known
        if source and title.endswith(" - " + source):
            title = title[: -(len(source) + 3)].strip()
        snippet = desc or title
        if pub or source:
            prefix = " · ".join(x for x in (pub, source) if x)
            snippet = f"{prefix} — {snippet}"[:400]
        out.append(SearchHit(
            title=title, url=link, snippet=snippet, engine="google_news",
            kind="url", published_at=pub, publisher=source,
        ))
        if len(out) >= k:
            break
    return out


def parse_bing_news_rss(body: str, k: int = 8) -> list[SearchHit]:
    out: list[SearchHit] = []
    for item in re.findall(r"<item\b[^>]*>(.*?)</item>", body or "", re.S | re.I):
        title = _clean(_rss_tag(item, "title"), 220)
        link = _unwrap_bing_news_url(_rss_tag(item, "link"))
        pub = _parse_pubdate(_rss_tag(item, "pubDate"))
        source = _clean(_rss_tag(item, "News:Source") or _rss_tag(item, "source"), 100)
        desc = _clean(_rss_tag(item, "description"), 350)
        if not title or not link.startswith(("http://", "https://")):
            continue
        snippet = desc or title
        if pub or source:
            prefix = " · ".join(x for x in (pub, source) if x)
            snippet = f"{prefix} — {snippet}"[:400]
        out.append(SearchHit(
            title=title, url=link, snippet=snippet, engine="bing_news",
            kind="url", published_at=pub, publisher=source,
        ))
        if len(out) >= k:
            break
    return out


def parse_hn_algolia(body: str, k: int = 8) -> list[SearchHit]:
    out: list[SearchHit] = []
    try:
        data = json.loads(body or "{}")
    except ValueError:
        return out
    for hit in (data.get("hits") or []):
        title = _clean(hit.get("title") or hit.get("story_title") or "", 220)
        oid = str(hit.get("objectID") or "")
        url = (hit.get("url") or "").strip() or (f"https://news.ycombinator.com/item?id={oid}" if oid else "")
        pub = _parse_pubdate(str(hit.get("created_at") or ""))
        if not title or not url.startswith(("http://", "https://")):
            continue
        pts = hit.get("points")
        cmts = hit.get("num_comments")
        meta = []
        if pub:
            meta.append(pub)
        meta.append("Hacker News")
        if isinstance(pts, int):
            meta.append(f"{pts} pts")
        if isinstance(cmts, int):
            meta.append(f"{cmts} comments")
        out.append(SearchHit(
            title=title, url=url, snippet=" · ".join(meta), engine="hn_algolia",
            kind="url", published_at=pub, publisher=_base_domain(url) or "Hacker News",
        ))
        if len(out) >= k:
            break
    return out


def _fetch_text_for_news(url: str, fetcher, timeout: float = 10.0) -> str:
    res = fetcher(url, timeout)
    if isinstance(res, tuple):
        status, body = res[0], res[1]
        if int(status) != 200:
            return ""
        return body.decode("utf-8", errors="replace") if isinstance(body, (bytes, bytearray)) else str(body or "")
    return str(res or "")


def search_news(
    query: str,
    *,
    lang: str = "ar",
    k: int = 8,
    fetcher=None,
    days: int = 30,
    today: datetime | None = None,
    timeout: float = 10.0,
) -> list[SearchHit]:
    """Search free keyless news sources (Google News RSS, Bing News RSS, HN Algolia) in EN + AR + topic language."""
    q = (query or "").strip()
    if not q:
        return []
    fetch_fn = fetcher or sr.default_fetch
    now = today or datetime.now(timezone.utc)
    cutoff_str = (now - timedelta(days=max(1, days))).strftime("%Y-%m-%d")

    topic_lang = detect_topic_language(q)
    locales = ["en"]
    if lang == "ar" or re.search(r"[\u0600-\u06FF]", q):
        locales.append("ar")
    if topic_lang and topic_lang not in locales and topic_lang in _GNEWS_LOCALE:
        locales.append(topic_lang)

    raw_hits: list[SearchHit] = []
    # 1. Bing News RSS (returns direct publisher URLs after unwrapping)
    try:
        bing_url = f"{BING_NEWS_RSS_URL}?{urlencode({'q': q, 'format': 'rss'})}"
        body = _fetch_text_for_news(bing_url, fetch_fn, timeout=timeout)
        if body:
            raw_hits.extend(parse_bing_news_rss(body, k=k))
    except Exception:
        pass

    # 2. Google News RSS across selected locales (EN, AR, and topic language)
    for loc in locales:
        hl, gl, ceid = _GNEWS_LOCALE.get(loc, _GNEWS_LOCALE["en"])
        try:
            gurl = f"{GOOGLE_NEWS_RSS_URL}?{urlencode({'q': q, 'hl': hl, 'gl': gl, 'ceid': ceid})}"
            body = _fetch_text_for_news(gurl, fetch_fn, timeout=timeout)
            if body:
                raw_hits.extend(parse_google_news_rss(body, k=max(4, k // 2 + 2)))
        except Exception:
            pass

    # 3. Hacker News Algolia API (exact dates & direct URLs, great for tech/AI)
    try:
        hn_url = f"{HN_ALGOLIA_URL}?{urlencode({'query': q, 'tags': 'story', 'hitsPerPage': min(k, 8)})}"
        body = _fetch_text_for_news(hn_url, fetch_fn, timeout=timeout)
        if body:
            raw_hits.extend(parse_hn_algolia(body, k=min(k, 8)))
    except Exception:
        pass

    # Deduplicate by normalized URL and title
    deduped: list[SearchHit] = []
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    for h in raw_hits:
        u = (h.url or "").strip().rstrip("/")
        t = re.sub(r"\s+", " ", (h.title or "").lower()).strip()
        if not u or u in seen_urls or (t and t in seen_titles):
            continue
        seen_urls.add(u)
        if t:
            seen_titles.add(t)
        deduped.append(h)

    # Prefer items within last N days, sorted newest first; keep older only if not enough fresh items
    fresh = [h for h in deduped if h.published_at and h.published_at >= cutoff_str]
    older = [h for h in deduped if not (h.published_at and h.published_at >= cutoff_str)]
    fresh.sort(key=lambda h: h.published_at, reverse=True)
    older.sort(key=lambda h: h.published_at or "", reverse=True)
    return (fresh + older)[:k]


def _default_wiki_fetcher():
    from .webtool import PublicFetcher
    return PublicFetcher()


def search_web(
    query: str,
    *,
    lang: str = "ar",
    k: int = 5,
    fetcher=None,
    wiki_fetcher=None,
    post=None,
    env=None,
    _web_only: bool = False,
) -> list[SearchHit]:
    """Search across free keyless engines (DuckDuckGo HTML/Lite, Wikipedia, Wikidata) and Tavily only if key is set."""
    q = (query or "").strip()
    if not q:
        return []
    out: list[SearchHit] = []
    seen_urls: set[str] = set()

    def _add(hit: SearchHit) -> None:
        u = (hit.url or "").strip()
        if not u or u in seen_urls:
            return
        seen_urls.add(u)
        out.append(hit)

    news_hits: list[SearchHit] = []
    if is_news_query(q):
        try:
            news_hits = search_news(q, lang=lang, k=k, fetcher=fetcher)
            for h in news_hits:
                _add(h)
        except Exception:
            pass

    ddg_hits: list[SearchHit] = []
    try:
        ddg_hits = ddg_search(q, fetcher=fetcher, k=k)
        for h in ddg_hits:
            _add(h)
    except Exception:
        pass

    if not ddg_hits and not news_hits and not _web_only:
        try:
            news_hits = search_news(q, lang=lang, k=min(k, 5), fetcher=fetcher)
            for h in news_hits:
                _add(h)
        except Exception:
            pass

    owned = None
    if _web_only:
        wiki_fetcher = None
    elif wiki_fetcher is None and fetcher is None and not ddg_hits:
        try:
            owned = wiki_fetcher = _default_wiki_fetcher()
        except Exception:
            wiki_fetcher = None

    try:
        if wiki_fetcher is not None:
            used_fallback = False
            if not ddg_hits:
                # Clear fallback when DuckDuckGo is challenged or empty: query both Wikipedias and Wikidata.
                try:
                    fallback = wiki_verify.encyclopedia(q, wiki_verify.CachedFetcher(wiki_fetcher), lang=lang)
                except Exception:
                    fallback = []
                for src in fallback:
                    eng = "wikidata" if _base_domain(src.url) == "wikidata.org" else "wikipedia"
                    _add(SearchHit(title=src.title, url=src.url, snippet=src.text[:600], engine=eng, kind="url"))
                used_fallback = bool(fallback)
            if not used_fallback:
                candidates = wiki_verify.entity_candidates(q, limit=1)
                entity_q = candidates[0] if candidates else q
                for wl in ((lang, "en") if lang != "en" else ("en",)):
                    try:
                        found = wikipedia(q, wiki_fetcher, lang=wl, k=min(3, k))
                    except Exception:
                        found = []
                    for src in found:
                        _add(SearchHit(title=src.title, url=src.url, snippet=src.text[:400], engine="wikipedia", kind="url"))
                    if ddg_hits and len([h for h in out if h.engine == "wikipedia"]) >= 2:
                        break
                try:
                    for src in wikidata(entity_q, wiki_fetcher, lang=lang, k=min(2, k)):
                        _add(SearchHit(title=src.title, url=src.url, snippet=src.text[:300], engine="wikidata", kind="url"))
                except Exception:
                    pass
    finally:
        if owned is not None:
            owned.close()

    tkey = tavily_key(env)
    if tkey:
        try:
            for src in tavily(q, post=post, key=tkey, k=min(3, k)):
                _add(SearchHit(title=src.title, url=src.url, snippet=src.text[:400], engine="tavily", kind="claim"))
        except Exception:
            pass

    return out[: max(k, 6)]


def render_search_results(query: str, hits: list[SearchHit], *, lang: str = "ar") -> str:
    if not hits:
        return (
            f"ما قدرت أوصل لنتائج بحث حية عن «{query}» هلأ، فما بقدر أجيبلك معلومات مؤكدة بدون مصدر."
            if lang == "ar"
            else f"Could not reach live search results for «{query}» right now, so I cannot confirm anything."
        )
    lines = [
        f"نتائج البحث عن «{query}» ({len(hits)} مصادر):" if lang == "ar"
        else f"Search results for «{query}» ({len(hits)} sources):",
        "",
    ]
    for i, h in enumerate(hits[:5], 1):
        snip = f"\n   «{h.snippet[:220]}»" if h.snippet else ""
        lines.append(f"{i}. {h.title}\n   {h.url}{snip}")
    return "\n".join(lines)


# ---------------------------------------------------------------- open URL (reusing site_review)

def open_url(url: str, *, fetcher=None, timeout: float = 10.0) -> PageSummary:
    """Read one public URL read-only via site_review (SSRF guard, robots.txt, GET-only, size/timeout caps)."""
    raw = (url or "").strip().rstrip(".,،؛:!؟)")
    if raw and not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    try:
        res = sr.site_review(
            raw,
            max_pages=1,
            max_text_per_page=3500,
            max_total_text=3500,
            timeout=timeout,
            rate_limit_s=0.0,
            max_extra_link_checks=0,
            fetcher=fetcher,
        )
    except sr.SiteReviewError as e:
        return PageSummary(url=raw, ok=False, error=str(e))
    except Exception as e:
        return PageSummary(url=raw, ok=False, error=type(e).__name__)
    if not res.pages:
        return PageSummary(url=res.root_url, ok=False, error="لم يتم جلب أي صفحة")
    pg = res.pages[0]
    if not pg.verified:
        return PageSummary(
            url=pg.url,
            ok=False,
            status=pg.http_status,
            error=pg.unverified_reason or f"HTTP {pg.http_status}",
        )
    return PageSummary(
        url=pg.url,
        ok=True,
        status=pg.http_status,
        title=pg.title,
        description=pg.meta_description,
        headings=([h for lvl in ("h1", "h2", "h3") for h in (pg.headings.get(lvl) or [])][:6] if isinstance(pg.headings, dict) else list(pg.headings)[:6]),
        excerpt=pg.visible_text[:1400],
        injection_notes=list(pg.injection_notes),
    )


def render_open_url(page: PageSummary, *, lang: str = "ar") -> str:
    """Render a strictly grounded summary of one opened webpage (never falls back to memory)."""
    if not page.ok:
        why = page.error or f"HTTP {page.status}"
        return (
            f"ما قدرت أفتح الرابط {page.url} حالياً ({why})، فما بقدر أحكيلك شو فيه بدون ما أقرأه."
            if lang == "ar"
            else f"I couldn't open {page.url} right now ({why}), so I won't guess what's on it."
        )
    lines = [
        f"فتحت الرابط: {page.url}" if lang == "ar" else f"Opened: {page.url}",
    ]
    if page.title:
        lines.append((f"العنوان: {page.title}" if lang == "ar" else f"Title: {page.title}"))
    if page.description:
        lines.append((f"الوصف: {page.description}" if lang == "ar" else f"Description: {page.description}"))
    if page.headings:
        hd = " · ".join(page.headings[:5])
        lines.append((f"العناوين الرئيسية: {hd}" if lang == "ar" else f"Main headings: {hd}"))
    if page.excerpt:
        lines.append("")
        lines.append((f"مقتطف من الصفحة:\n«{page.excerpt[:700]}»" if lang == "ar"
                      else f"Page excerpt:\n«{page.excerpt[:700]}»"))
    if page.injection_notes:
        lines.append("")
        lines.append("⚠️ ملاحظة: الصفحة فيها نصوص بتشبه أوامر تعليمات، تجاهلتها كبيانات غير موثوقة." if lang == "ar"
                     else "⚠️ Note: instruction-like text on the page was ignored as untrusted data.")
    return "\n".join(lines)


# ---------------------------------------------------------------- claim verification (>=2 independent sources)

_NEG_RE = re.compile(r"\b(?:not|never|false|incorrect|myth|no\s+longer|wasn't|didn't)\b|ليس|ليست|غير\s+صحيح|خاطئ|لم\s+ت", re.I)


def _ddg_fallback_note(statuses: list[str], lang: str) -> str:
    if not statuses or any(x.endswith(":ok") for x in statuses):
        return ""
    challenged = any(x.endswith((":challenge", ":blocked")) for x in statuses)
    if lang == "ar":
        why = "DuckDuckGo رفض البحث أو طلب تحقق" if challenged else "DuckDuckGo ما رجّع نتائج"
        return f"{why}، فاستخدمت ويكيبيديا (العربية والإنجليزية) وويكي داتا كبديل."
    why = "DuckDuckGo blocked or challenged the search" if challenged else "DuckDuckGo returned no results"
    return f"{why}; used Wikipedia (Arabic and English) and Wikidata as a fallback."


def _quote_for(clause: str, src: Source, stance: str) -> str:
    """Quote the sentence that actually supports or contradicts the claim."""
    best = ""
    best_score = -1
    qs = fact_check.extract_quantities(clause)
    ck = keywords(clause)
    for sent in fact_check._sentences(src.text):
        k = fact_check.evidence_keywords(src, sent)
        overlap = len(ck & k)
        score = overlap
        sq = fact_check.extract_quantities(sent)
        matched = any(fact_check.quantities_match(q, x) for q in qs for x in sq)
        if stance == "support" and matched and overlap:
            score += 10
        elif stance == "conflict" and overlap >= 2 and any(
            fact_check.quantities_compatible_for_conflict(q, x) for q in qs for x in sq
        ):
            score += 10
        if score > best_score:
            best, best_score = sent, score
    return (best or src.text)[:240]


def verify_claim(
    claim: str,
    *,
    lang: str = "ar",
    fetcher=None,
    wiki_fetcher=None,
    post=None,
    env=None,
    open_top: int = 2,
) -> VerificationResult:
    """Verify a claim (or multi-clause claims) against >=2 independent domains with citations (URL + quoted snippet)."""
    owned = None
    active_wiki = wiki_fetcher
    if active_wiki is None and fetcher is None:
        try:
            owned = active_wiki = _default_wiki_fetcher()
        except Exception:
            active_wiki = None
    state = {"statuses": [], "unavailable": False}
    token = _DDG_STATE.set(state)
    try:
        res = _verify_claim(
            claim, lang=lang, fetcher=fetcher,
            wiki_fetcher=wiki_verify.CachedFetcher(active_wiki) if active_wiki is not None else None,
            post=post, env=env, open_top=open_top,
        )
        res.ddg_statuses = list(state["statuses"])
        return res
    finally:
        _DDG_STATE.reset(token)
        if owned is not None:
            owned.close()


def _verify_claim(claim: str, *, lang: str, fetcher, wiki_fetcher, post, env, open_top: int) -> VerificationResult:
    clauses = split_clauses(claim)
    res = VerificationResult(query=claim)
    all_domains_reached: set[str] = set()

    for clause in clauses:
        q = query_for(clause) or clause[:80]
        # If a caller injects only a web fetcher, do not create a real default network client.
        hits = search_web(q, lang=lang, k=5, fetcher=fetcher, wiki_fetcher=None, post=post, env=env,
                          _web_only=True)
        # Optionally open up to open_top distinct-domain results when snippets are thin
        opened_domains: set[str] = set()
        sources: list[Source] = []
        hit_map: dict[str, SearchHit] = {}

        for h in hits:
            text = h.snippet
            kind = h.kind
            if len(text) < 180 and len(opened_domains) < open_top and h.domain not in opened_domains and h.engine == "duckduckgo":
                pg = open_url(h.url, fetcher=fetcher)
                if pg.ok and pg.excerpt:
                    text = _clean(f"{pg.title}. {pg.description}. {pg.excerpt}", limit=MAX_TEXT)
                    kind = "url"
                    opened_domains.add(h.domain)
            if text:
                all_domains_reached.add(h.domain)
                src = Source(h.title, kind, text, "", h.url)
                sources.append(src)
                hit_map[src.ref()] = SearchHit(h.title, h.url, text[:260], h.engine, h.domain, kind)

        # Always consult both Wikipedia editions and Wikidata, independently of DuckDuckGo.
        if wiki_fetcher is not None:
            try:
                for src in wiki_verify.encyclopedia(clause, wiki_fetcher, lang=lang):
                    sources = [old for old in sources if old.url != src.url]
                    sources.append(src)
                    all_domains_reached.add(_base_domain(src.url))
            except Exception as e:
                log.info("encyclopedia verification failed: %s", type(e).__name__)

        quants = fact_check.extract_quantities(clause)
        kw = keywords(clause)
        support_domains: set[str] = set()
        conflict_domains: set[str] = set()
        citations: list[Citation] = []
        seen_cite_urls: set[str] = set()

        if quants:
            # Evaluate each source independently for numeric claims
            for src in sources:
                dom = _base_domain(src.url)
                lc_list = fact_check.check_report(clause, [src])
                statuses = [nc.status for lc in lc_list for nc in lc.numbers]
                if not statuses:
                    continue
                if fact_check.CONFLICT in statuses:
                    conflict_domains.add(dom)
                    stance = "conflict"
                elif all(st in (fact_check.PROVEN, fact_check.CLAIM) for st in statuses):
                    support_domains.add(dom)
                    stance = "support"
                else:
                    stance = "neutral"
                if stance != "neutral" and src.url not in seen_cite_urls:
                    seen_cite_urls.add(src.url)
                    citations.append(Citation(src.title, src.url, dom, _quote_for(clause, src, stance), stance))
        else:
            # Non-numeric textual claim: require keyword overlap across independent domains
            claim_neg = bool(_NEG_RE.search(clause))
            for src in sources:
                dom = _base_domain(src.url)
                sk = keywords(src.text)
                for sent in fact_check._sentences(src.text) if src.aliases else []:
                    sk |= fact_check.evidence_keywords(src, sent)
                overlap = kw & sk
                if len(overlap) < min(2, max(1, len(kw))):
                    continue
                src_neg = bool(_NEG_RE.search(src.text))
                if src_neg != claim_neg:
                    conflict_domains.add(dom)
                    stance = "conflict"
                else:
                    support_domains.add(dom)
                    stance = "support"
                if src.url not in seen_cite_urls:
                    seen_cite_urls.add(src.url)
                    citations.append(Citation(src.title, src.url, dom, _quote_for(clause, src, stance), stance))

        reached = {_base_domain(src.url) for src in sources if src.url}
        if conflict_domains:
            status = fact_check.CONFLICT
            note = ""
        elif len(support_domains) >= 2:
            status = fact_check.PROVEN
            note = ""
        elif len(reached) == 1:
            status = fact_check.NONE
            only = next(iter(reached))
            if support_domains:
                note = (
                    f"وصلت لمصدر واحد بس ({only})، وهو بيدعم المعلومة، لكن ما بقدر أثبتها بدون مصدرين مستقلين على الأقل."
                    if lang == "ar" else
                    f"Only one source was reachable ({only}); it supports the claim, but at least 2 independent sources are needed to confirm it."
                )
            else:
                note = (
                    f"وصلت لمصدر واحد بس ({only})، وما لقيت فيه ما يثبت المعلومة. ما بقدر أثبتها أو أنفيها."
                    if lang == "ar" else
                    f"Only one source was reachable ({only}), and it does not establish the claim. I cannot confirm or deny it."
                )
        elif len(support_domains) == 1:
            status = fact_check.NONE
            note = (
                "لقيت مصدر واحد بس بيدعم المعلومة، وما قدرت أأكدها من مصدرين مستقلين على الأقل."
                if lang == "ar"
                else "Only 1 source matched; could not confirm across >=2 independent sources."
            )
        else:
            status = fact_check.NONE
            note = (
                "وصلت لمصادر حية، لكن ولا مصدر منها أثبت المعلومة أو نفاها."
                if lang == "ar" and reached else
                "Live sources were reached, but none confirmed or contradicted the claim." if reached else ""
            )

        res.claims.append(ClaimVerification(
            claim=clause,
            status=status,
            citations=citations[:4],
            independent_support=len(support_domains),
            independent_conflict=len(conflict_domains),
            note=note,
        ))

    res.reachable_sources = len(all_domains_reached)
    return res


def render_verification(res: VerificationResult, *, lang: str = "ar") -> str:
    if res.reachable_sources == 0:
        return (
            "ما قدرت أوصل لمصادر حية هلأ لأتحقق من المعلومة، فما بقدر أثبتها أو أنفيها."
            if lang == "ar"
            else "I couldn't reach live sources right now to verify this, so I cannot confirm or deny it."
        )
    lab = {
        fact_check.PROVEN: "مثبت" if lang == "ar" else "verified",
        fact_check.CONFLICT: "متعارض" if lang == "ar" else "conflicting",
        fact_check.NONE: "بلا مصدر" if lang == "ar" else "unsourced",
    }
    lines = ["نتيجة التحقق من المصادر الحية:" if lang == "ar" else "Live source verification:", ""]
    fallback = _ddg_fallback_note(res.ddg_statuses, lang)
    if fallback:
        lines.extend([fallback, ""])
    for i, cv in enumerate(res.claims, 1):
        lines.append(f"{i}. {cv.claim}")
        lines.append(f"   الحكم: {lab[cv.status]}" if lang == "ar" else f"   Verdict: {lab[cv.status]}")
        if cv.note:
            lines.append(f"   ملاحظة: {cv.note}" if lang == "ar" else f"   Note: {cv.note}")
        for c in cv.citations[:3]:
            lines.append(f"   • {c.url}\n     «{c.snippet[:200]}»")
    return "\n".join(lines)


# ---------------------------------------------------------------- fact_check sources_for (clause-aware)

def sources_for(lines: list[str], fetcher, *, lang: str = "en", post=None, env=None,
                max_lines: int = 3, web_fetcher=None) -> list[Source]:
    """Outside sources per claim clause for lines that carry numbers. Empty when web eyes are off. Never raises."""
    if not enabled(env):
        return []
    clauses: list[str] = []
    for ln in lines:
        for cl in split_clauses(ln):
            if re.search(r"\d", cl):
                clauses.append(cl)
    out, index = [], {}
    cached = wiki_verify.CachedFetcher(fetcher) if fetcher is not None else None
    state = {"statuses": [], "unavailable": False}
    token = _DDG_STATE.set(state)
    try:
        for clause in clauses[: max(max_lines, 6)]:
            q = query_for(clause)
            if not q:
                continue

            def _encyclopedia(clause=clause):
                found = wiki_verify.encyclopedia(clause, cached, lang=lang) if cached is not None else []
                if found or cached is None:
                    return found
                # No identifiable entity: fall back to the ordinary keyword search in both languages.
                fallback: list[Source] = []
                for fn in (
                    lambda: wikipedia(q, cached, "ar" if lang == "ar" else "en"),
                    lambda: wikipedia(q, cached, "en" if lang == "ar" else "ar"),
                    lambda: wikidata(q, cached, lang),
                ):
                    try:
                        fallback.extend(fn())
                    except Exception:
                        continue
                return fallback

            lookups = [
                _encyclopedia,
                lambda q=q: tavily(q, post=post, key=tavily_key(env)),
            ]
            if web_fetcher is not None:
                def _ddg(q=q):
                    return [
                        Source(f"web: {h.title[:100]}", "url", h.snippet, "", h.url)
                        for h in ddg_search(q, fetcher=web_fetcher, k=MAX_RESULTS)
                        if h.snippet
                    ]
                lookups.append(_ddg)
            for fn in lookups:
                try:
                    for src in fn():
                        if src.url not in index:
                            index[src.url] = len(out)
                            out.append(src)
                        else:
                            # The same page can support another clause with a different sentence.
                            pos = index[src.url]
                            old = out[pos]
                            if src.text and src.text != old.text:
                                merged = old.text if src.text in old.text else (old.text + " " + src.text)
                                aliases = tuple(dict.fromkeys(old.aliases + src.aliases))
                                out[pos] = replace(old, text=merged[:MAX_TEXT * 2], aliases=aliases)
                except Exception:
                    continue       # a failed or refused outside lookup never breaks the check
    finally:
        _DDG_STATE.reset(token)
    return out


# ---------------------------------------------------------------- natural-language web intent routing

_OPEN_VERB_RE = re.compile(
    r"(?:شوف|افتح|اقرأ|اقرا|ادخل(?:\s+على)?|تصفح|شو\s+(?:في|بتشوف)|احكيلي\s+شو\s+(?:في|بتشوف)|"
    r"\b(?:open|visit|read|browse|check\s+(?:the\s+)?(?:site|website|page|url|link)|look\s+at)\b)",
    re.I,
)
_SITE_WORD_RE = re.compile(r"(?:موقع|رابط|صفحة|لينك|\b(?:site|website|url|link|page)\b)", re.I)
_SEARCH_INTENT_RE = re.compile(
    r"^\s*(?:ابحث(?:لي)?\s+(?:عن|على|في(?:\s+النت|\s+الويب|\s+جوجل)?\s+عن?)?|"
    r"(?:دور|دوّر)(?:لي)?\s+(?:على\s+النت|بالنت|في\s+النت)\s+(?:عن|على)?|"
    r"جيبلي\s+من\s+النت\s+|"
    r"(?:search(?:\s+the\s+web)?\s+(?:for\s+)?|web\s+search\s*[:：]?\s*|google\s+|look\s+up\s+))(.+)$",
    re.I | re.S,
)
_VERIFY_INTENT_RE = re.compile(
    r"^\s*(?:(?:اتحقق|تحقق|تأكد|تاكد|تأكدلي|تاكدلي)\s+من\s+(?:صحة\s+|معلومة\s*[:：]?\s*)?|"
    r"افحص\s+(?:صحة|معلومة)\s*[:：]?\s*|"
    r"(?:verify|fact[\s-]?check)\s*[:：]?\s*)(.+)$",
    re.I | re.S,
)
_NUMBERS_CMD_RE = re.compile(r"^\s*(?:افحص|افحصلي|دقق|تحقق\s+من|راجع)\s+(?:ال)?(?:ارقام|أرقام)", re.I)


def detect_web_intent(text: str) -> tuple[str, str] | None:
    """Detect natural-language web intents: ('open_url', url) | ('verify', claim) | ('search', query) | None."""
    t = (text or "").strip()
    if not t or t.startswith("/") or _NUMBERS_CMD_RE.search(t):
        return None
    m_url = _URL_RE.search(t)
    if m_url and (_OPEN_VERB_RE.search(t) or _SITE_WORD_RE.search(t) or len(t) <= len(m_url.group(0)) + 25):
        return ("open_url", m_url.group(0).rstrip(".,،؛:!؟)"))
    if _OPEN_VERB_RE.search(t) and _SITE_WORD_RE.search(t):
        m_dom = _BARE_DOMAIN_RE.search(t)
        if m_dom:
            return ("open_url", "https://" + m_dom.group(1).rstrip(".,،؛:!؟)"))
    m_ver = _VERIFY_INTENT_RE.match(t)
    if m_ver:
        body = m_ver.group(1).strip(" :：")
        if body:
            return ("verify", body)
    m_src = _SEARCH_INTENT_RE.match(t)
    if m_src:
        q = m_src.group(1).strip(" :：")
        if q:
            return ("search", q)
    return None


# ---------------------------------------------------------------- read-only public Mizan passport (no key)

_MIZAN_STATS_RE = re.compile(
    r"(?:إحصائيات|احصائيات|أرقام|ارقام|نتائج|جواز|تقييم|وضع|حالة|معرفتك).*(?:ميزان|mizan|qants|كانتس)|"
    r"(?:ميزان|mizan|qants|كانتس).*(?:إحصائيات|احصائيات|أرقام|ارقام|نتائج|جواز|تقييم|دقة|تغطية|brier|ece|stats|passport|status|today|اليوم)",
    re.I,
)


def wants_mizan_stats(text: str) -> bool:
    return bool(_MIZAN_STATS_RE.search(text or ""))


def _num(x):
    """A passport figure as a number or None. The public passport nests some figures (accuracy, coverage) in a
    dict with a «value»; a version with no record has them as null (30/12/2026: float(dict) crashed the reply)."""
    if isinstance(x, dict):
        x = x.get("value")
    if isinstance(x, bool) or x is None:
        return None
    try:
        return float(x) if not isinstance(x, int) else x
    except (TypeError, ValueError):
        return None


def fetch_public_passport(*, url: str = PUBLIC_PASSPORT_URL, fetcher=None, timeout: float = 10.0) -> dict | None:
    """Read-only GET of the public Mizan passport (never reads or sends MIZAN_API_KEY)."""
    active = sr.default_fetch if fetcher is None else fetcher
    try:
        status, _ctype, body = sr._call_fetcher(active, url, method="GET", timeout=timeout)
    except Exception:
        return None
    if status != 200 or not body:
        return None
    try:
        text_body = body.decode("utf-8", errors="replace") if isinstance(body, (bytes, bytearray)) else str(body)
        data = json.loads(text_body)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    ver = str(data.get("current_version") or data.get("agent_version") or "")
    versions = data.get("versions") if isinstance(data.get("versions"), dict) else {}
    cur = versions.get(ver) if ver and isinstance(versions.get(ver), dict) else data.get("current") or data
    if not isinstance(cur, dict):
        cur = {}
    ov = cur.get("overall") if isinstance(cur.get("overall"), dict) else cur
    prev = None                                   # the newest earlier version, for when the current one has no record
    for h in data.get("history") or []:
        if isinstance(h, dict) and isinstance(h.get("overall"), dict):
            prev = h
            break
    prev_info = None
    if prev is not None:
        pov = prev["overall"]
        prev_info = {"version": str(prev.get("agent_version") or ""), "submitted": _num(pov.get("submitted")),
                     "resolved": _num(pov.get("resolved")), "accuracy": _num(pov.get("accuracy")),
                     "mean_confidence": _num(pov.get("mean_confidence")), "coverage": _num(pov.get("coverage")),
                     "brier": _num(pov.get("brier")), "ece": _num(pov.get("expected_calibration_error")),
                     "last_resolved": ((pov.get("accuracy") or {}).get("window") or {}).get("to")
                     if isinstance(pov.get("accuracy"), dict) else None}
    return {
        "previous": prev_info,
        "url": url,
        "version": ver or str(cur.get("agent_version") or "1.3"),
        "status": str(cur.get("status") or data.get("status") or ""),
        "submitted": _num(cur.get("total_submitted", cur.get("submitted", ov.get("total_submitted", ov.get("submitted"))))),
        "resolved": _num(cur.get("total_resolved", cur.get("resolved", ov.get("total_resolved", ov.get("resolved"))))),
        "answered": _num(ov.get("answered", cur.get("answered"))),
        "accuracy": _num(ov.get("accuracy")),
        "mean_confidence": _num(ov.get("mean_confidence")),
        "coverage": _num(ov.get("coverage")),
        "brier": _num(ov.get("brier")),
        "ece": _num(ov.get("expected_calibration_error", ov.get("ece"))),
        "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    }


def format_public_passport_block(info: dict, *, lang: str = "ar") -> str:
    """Short grounded live-passport summary block."""
    if not info:
        return ""
    ver = info.get("version") or "?"
    sub = info.get("submitted")
    res = info.get("resolved")
    acc = info.get("accuracy")
    conf = info.get("mean_confidence")
    cov = info.get("coverage")
    brier = info.get("brier")
    ece = info.get("ece")
    parts = [f"النسخة {ver}" if lang == "ar" else f"version {ver}"]
    if sub is not None:
        parts.append(f"مسجّل: {sub}" if lang == "ar" else f"submitted: {sub}")
    if res is not None:
        parts.append(f"محسوم: {res}" if lang == "ar" else f"resolved: {res}")
    if acc is not None:
        parts.append(f"الدقة: {round(float(acc) * 100, 1)}%" if float(acc) <= 1.0 else f"الدقة: {acc}%")
    if conf is not None:
        parts.append(f"متوسط الثقة: {round(float(conf) * 100, 1)}%" if float(conf) <= 1.0 else f"متوسط الثقة: {conf}%")
    if cov is not None:
        parts.append(f"التغطية: {round(float(cov) * 100, 1)}%" if float(cov) <= 1.0 else f"التغطية: {cov}%")
    if brier is not None:
        parts.append(f"Brier: {brier}")
    if ece is not None:
        parts.append(f"ECE: {ece}")
    body = " · ".join(parts)
    prev = info.get("previous")
    if prev and not res and lang == "ar":          # a new version with nothing resolved: show the last full record
        pp = [f"النسخة {prev.get('version') or '?'}"]
        for key, label, pct in (("submitted", "مسجّل", False), ("resolved", "محسوم", False), ("accuracy", "الدقة", True),
                                ("mean_confidence", "متوسط الثقة", True), ("coverage", "التغطية", True),
                                ("brier", "Brier", False), ("ece", "ECE", False)):
            v = prev.get(key)
            if v is not None:
                pp.append(f"{label}: {round(v * 100, 1)}%" if pct and v <= 1 else f"{label}: {v}")
        if prev.get("last_resolved"):
            pp.append(f"آخر حسم: {prev['last_resolved']}")
        body += ". وآخر سجل كامل: " + " · ".join(pp)
    if lang == "ar":
        return f"بيانات جواز ميزان الحي ({info.get('url', PUBLIC_PASSPORT_URL)}): {body}."
    return f"Live Mizan passport ({info.get('url', PUBLIC_PASSPORT_URL)}): {body}."
