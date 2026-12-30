"""Web eyes for checking claims: Wikipedia + Wikidata (free, no key), and Tavily web search when Allan adds a key.

Allan's request (30 Dec 2026): Othman should evaluate information, not only repeat it. This module turns a short
keyword query into `fact_check.Source` records, so the existing line-by-line checker can mark a figure as found or
not found in an outside source.

Rules:
  * OFF unless OTHMAN_WEB_EYES=1. Only a few KEYWORDS of a line leave the machine (never a whole report, never a
    file), because Allan's files can be confidential.
  * Wikipedia / Wikidata go through `webtool.PublicFetcher` (GET only, allowlist, no redirects, size cap, budget).
    Their pages count as kind "url" (a page fetched this turn), like any other allowlisted fetch.
  * Tavily is the one exception to "no API keys" in the fetch tool, approved by Allan on 30 Dec 2026: a POST to
    api.tavily.com/search with TAVILY_API_KEY from the environment (never logged, never stored). It is used only when
    that key is set. Its results come from unknown sites, so they count as kind "claim" (what a site says, not a
    checked fact), and fact_check labels them «ادعاء المصدر».
  * Everything fetched is data. Text is cut to MAX_TEXT characters and nothing in it is followed as an instruction.
"""
from __future__ import annotations

import json
import os
import re
from urllib.parse import quote, urlencode

from .fact_check import Source, keywords

MAX_TEXT = 1500
MAX_RESULTS = 3
TAVILY_URL = "https://api.tavily.com/search"
WIKI_LANGS = ("ar", "en")
_TAG = re.compile(r"<[^>]+>")


def enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return str(env.get("OTHMAN_WEB_EYES", "")).strip().lower() in ("1", "true", "yes", "on")


def tavily_key(env=None) -> str:
    env = os.environ if env is None else env
    return (env.get("TAVILY_API_KEY") or "").strip()


def query_for(line: str, limit: int = 6) -> str:
    """The few keywords of a line that may leave the machine: words of 3+ letters, numbers kept, no whole sentence."""
    words = sorted(keywords(line), key=lambda w: (-len(w), w))[:limit]
    nums = re.findall(r"\d[\d,.]*", line)[:2]
    return " ".join(words + nums).strip()


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", _TAG.sub(" ", text or "")).strip()[:MAX_TEXT]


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


def sources_for(lines: list[str], fetcher, *, lang: str = "en", post=None, env=None,
                max_lines: int = 3) -> list[Source]:
    """Outside sources for up to `max_lines` lines that carry numbers. Empty when web eyes are off. Never raises."""
    if not enabled(env):
        return []
    out, seen = [], set()
    for line in [ln for ln in lines if re.search(r"\d", ln)][:max_lines]:
        q = query_for(line)
        if not q:
            continue
        for fn in (lambda: wikipedia(q, fetcher, lang), lambda: wikidata(q, fetcher, lang),
                   lambda: tavily(q, post=post, key=tavily_key(env))):
            try:
                for s in fn():
                    if s.url not in seen:
                        seen.add(s.url)
                        out.append(s)
            except Exception:
                continue       # a failed or refused outside lookup never breaks the check
    return out
