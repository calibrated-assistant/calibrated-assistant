"""AI radar (owner's spec, 9 Dec 2026): the daily source of the continuous-learning addendum.

Built on the self-learning rule (learning.py), not beside it:

1. Source. One site only: export.arxiv.org (the public arXiv API). arxiv.org/abs links are kept for citation and are
   never fetched. Nothing else is reachable from this module.
2. Safety (same philosophy as webtool.py). GET and https only, no keys and no cookies (a fresh client per request),
   20 s timeout, 2 MB cap, redirects are never followed (any 3xx is refused), the XML is parsed only after any
   DOCTYPE / ENTITY is refused (defusedxml is used when it is installed). At most ONE request a day, and at least
   3 seconds between any two requests (kept on disk, so a restart cannot skip it).
3. Scoring. Whole-word matches (\\b) only, so «rag» inside «average» does not count. Each keyword counts once, doubled
   when it is in the title. Our own topics weigh more. The window is the latest arXiv announcement batch (the
   14:00 US-Eastern weekday cut-offs), not a fixed 24 hours, so a weekend is never empty. Duplicates are removed by
   the arXiv id without its version (v1, v2).
4. Knowledge and calibration. Each paper that becomes a lesson is saved as a library source with
   source_kind="preprint" in Othman's real data folder, with JSON metadata. A preprint is a claim, not a fact: an
   answer resting on it is capped at 0.70 (books.UNSOURCED_CAP) and opens with «حسب بحث أولي لسا ما انراجع» and the
   link. The calibration threshold and cap (0.55 / 0.95) are not touched.
5. Learning. The top 3 papers a day (the addendum's limit) get a short Arabic summary: the idea, why it matters to
   us, and what we could test. Each becomes a LEARNED / UNTESTED skill tagged with its paper, never used in answers
   before a test from the external bank (skills.context_for shows TESTED only). A paper that contradicts a TESTED
   skill becomes a learning_gap (source "radar") and changes nothing. Spaced review: after 3 days, a week, a month.
6. Running. A daily scheduled task (kind "radar", made by Othman himself) on the task worker, after the arXiv
   announcement (about 01:00 UTC). The routine Groq model only, inside the self-learning daily call budget.
   /learning off stops the radar too.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import httpx

log = logging.getLogger(__name__)

API_HOST = "export.arxiv.org"
CITE_HOST = "arxiv.org"                       # citation links only; this module never fetches it
API_PATH = "/api/query"
TIMEOUT = 20.0
MAX_BYTES = 2_000_000
DAILY_REQUESTS = 1
MIN_GAP_SECONDS = 3.0
DAILY_PAPERS = 3                              # the continuous-learning addendum's limit
TOP_SHOWN = 5                                 # /radar
MAX_RESULTS = 300
MAX_LIBRARY_SOURCES = 12                      # radar sources kept in the library (the oldest are rotated out)
REVIEW_DAYS = (3, 7, 30)
TASK_ID = "radar-daily"
TASK_TIME = "03:30"                           # Jerusalem time: after the arXiv announcement (~01:00 UTC)
USER_AGENT = "calibrated-assistant/0.3 ai-radar (+https://github.com/calibrated-assistant/calibrated-assistant)"

CATEGORIES = ("cs.AI", "cs.CL", "cs.LG", "cs.MA")
QUERY_TERMS = ("calibration", "abstention", "uncertainty", "brier", "forecasting", "agent", "agents",
               "\"tool use\"", "memory", "retrieval", "reasoning", "hallucination")

# (label, pattern, weight). Our own topics weigh 3, the rest 1. Whole words only.
KEYWORDS: tuple[tuple[str, str, int], ...] = (
    ("calibration", r"calibrat(?:ion|ed|ing)", 3),
    ("abstention", r"abstention|abstain(?:s|ing)?", 3),
    ("uncertainty", r"uncertaint(?:y|ies)", 3),
    ("brier", r"brier", 3),
    ("forecasting", r"forecast(?:s|ing|er|ers)?", 3),
    ("agents", r"agents?|agentic|multi-agent", 3),
    ("tool use", r"tool[- ]use|tool[- ]using|tool[- ]calling|function[- ]calling", 3),
    ("memory", r"memory|memories", 3),
    ("rag", r"rag|retrieval[- ]augmented", 1),
    ("cot", r"cot|chain[- ]of[- ]thought", 1),
    ("moe", r"moe|mixture[- ]of[- ]experts", 1),
    ("vector", r"vectors?|embeddings?", 1),
    ("reasoning", r"reasoning", 1),
    ("hallucination", r"hallucinat(?:ion|ions|e|es|ing)", 1),
    ("evaluation", r"benchmarks?|evaluation", 1),
    ("planning", r"planning|planner", 1),
)
_COMPILED = tuple((label, re.compile(rf"\b(?:{pat})\b", re.I), w) for label, pat, w in KEYWORDS)

ATOM = "{http://www.w3.org/2005/Atom}"
ARXIV = "{http://arxiv.org/schemas/atom}"
_ID = re.compile(r"arxiv\.org/abs/([A-Za-z.\-]+/\d{7}|\d{4}\.\d{4,5})(?:v(\d+))?$")
_UNSAFE_XML = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)", re.I)


class RadarError(RuntimeError):
    """A refused or failed fetch, or unsafe XML. The radar skips the day; nothing is half-saved."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(s: str) -> datetime | None:
    try:
        return datetime.strptime(s.strip(), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (ValueError, AttributeError):
        return None


def _day(d: datetime | None = None) -> str:
    from .tasks import local_tz
    return (d or _now()).astimezone(local_tz()).strftime("%Y-%m-%d")


def _clean(text: str) -> str:
    return " ".join(str(text or "").split())


# ---------------------------------------------------------------- 2. the one allowed site

def check_url(url: str) -> str:
    """The URL if it is an https GET to export.arxiv.org's API on the default port; otherwise RadarError. No network."""
    try:
        p = urlsplit(url)
    except ValueError as e:
        raise RadarError(f"malformed URL: {e}") from e
    if p.scheme != "https":
        raise RadarError("only https is allowed")
    if p.username or p.password or "@" in (p.netloc or ""):
        raise RadarError("credentials in URLs are not allowed")
    if p.port not in (None, 443):
        raise RadarError("only the default port is allowed")
    if (p.hostname or "").lower() != API_HOST:
        raise RadarError(f"host not allowed for the radar: {p.hostname or '?'}")
    if p.path != API_PATH:
        raise RadarError("only the arXiv query API is allowed")
    return url


def query_url(max_results: int = MAX_RESULTS) -> str:
    cats = " OR ".join(f"cat:{c}" for c in CATEGORIES)
    terms = " OR ".join(f"abs:{t}" for t in QUERY_TERMS)
    q = {"search_query": f"({cats}) AND ({terms})", "sortBy": "submittedDate", "sortOrder": "descending",
         "start": 0, "max_results": int(max_results)}
    return f"https://{API_HOST}{API_PATH}?" + urlencode(q)


class ArxivFetcher:
    """GET-only client for export.arxiv.org. `transport` lets tests run without a network."""

    def __init__(self, *, transport: httpx.BaseTransport | None = None, timeout: float = TIMEOUT,
                 max_bytes: int = MAX_BYTES, sleep=time.sleep, monotonic=time.monotonic):
        self.transport, self.timeout, self.max_bytes = transport, timeout, max_bytes
        self.sleep, self.monotonic = sleep, monotonic
        self.log: list[dict] = []
        self._last = None

    def get(self, url: str) -> bytes:
        entry = {"method": "GET", "url": url, "t": _iso(_now())}
        self.log.append(entry)
        try:
            check_url(url)
        except RadarError as e:
            entry.update(ok=False, refused=True, error=str(e))
            raise
        if self._last is not None:                       # 3 s between any two requests from this fetcher
            wait = MIN_GAP_SECONDS - (self.monotonic() - self._last)
            if wait > 0:
                self.sleep(wait)
        self._last = self.monotonic()
        # a fresh client: no cookie jar survives, no keep-alive, redirects are never followed
        with httpx.Client(timeout=self.timeout, transport=self.transport, follow_redirects=False,
                          headers={"User-Agent": USER_AGENT, "Accept": "application/atom+xml, application/xml"}) as c:
            try:
                with c.stream("GET", url) as r:
                    entry["status"] = r.status_code
                    if 300 <= r.status_code < 400:
                        where = urlsplit(r.headers.get("location", "")).hostname or "?"
                        raise RadarError(f"redirect refused (HTTP {r.status_code} to {where})")
                    if r.status_code != 200:
                        raise RadarError(f"HTTP {r.status_code}")
                    buf = bytearray()
                    for chunk in r.iter_bytes():
                        buf += chunk
                        if len(buf) > self.max_bytes:
                            raise RadarError(f"response larger than {self.max_bytes} bytes")
            except (httpx.TimeoutException, httpx.TransportError) as e:
                entry.update(ok=False, error=type(e).__name__)
                raise RadarError(f"network error: {type(e).__name__}") from e
            except RadarError as e:
                entry.update(ok=False, error=str(e))
                raise
        entry.update(ok=True, bytes=len(buf))
        return bytes(buf)


# ---------------------------------------------------------------- parsing (safe XML)

@dataclass
class Paper:
    id: str                                   # without the version
    version: int
    title: str
    summary: str
    authors: list[str] = field(default_factory=list)
    published: str = ""
    updated: str = ""
    category: str = ""
    score: int = 0
    matched: list[str] = field(default_factory=list)

    @property
    def url(self) -> str:
        return f"https://{CITE_HOST}/abs/{self.id}"

    def to_dict(self) -> dict:
        return {"id": self.id, "version": self.version, "title": self.title, "summary": self.summary,
                "authors": self.authors, "published": self.published, "updated": self.updated,
                "category": self.category, "score": self.score, "matched": self.matched, "url": self.url,
                "source_kind": "preprint", "peer_reviewed": False}


def _xml_root(raw: bytes):
    if _UNSAFE_XML.search(raw or b""):
        raise RadarError("unsafe XML refused (DOCTYPE or ENTITY)")
    try:
        from defusedxml.ElementTree import fromstring           # used when installed; not a new dependency
    except ImportError:
        from xml.etree.ElementTree import fromstring
    try:
        return fromstring(raw)
    except Exception as e:                                       # ParseError, or defusedxml's own refusals
        raise RadarError(f"bad XML ({type(e).__name__})") from e


def split_id(raw_id: str) -> tuple[str, int] | None:
    m = _ID.search((raw_id or "").strip())
    if not m:
        return None
    return m.group(1), int(m.group(2) or 1)


def parse_feed(raw: bytes) -> list[Paper]:
    """Atom feed -> papers, de-duplicated by arXiv id without version (the highest version wins)."""
    root = _xml_root(raw)
    out: dict[str, Paper] = {}
    for e in root.findall(f"{ATOM}entry"):
        ident = split_id(e.findtext(f"{ATOM}id") or "")
        if ident is None:
            continue
        pid, ver = ident
        title = _clean(e.findtext(f"{ATOM}title") or "")
        if not title:
            continue
        cat = e.find(f"{ARXIV}primary_category")
        p = Paper(id=pid, version=ver, title=title[:400], summary=_clean(e.findtext(f"{ATOM}summary") or "")[:4000],
                  authors=[_clean(a.findtext(f"{ATOM}name") or "") for a in e.findall(f"{ATOM}author")][:20],
                  published=_clean(e.findtext(f"{ATOM}published") or ""),
                  updated=_clean(e.findtext(f"{ATOM}updated") or ""),
                  category=(cat.get("term", "") if cat is not None else ""))
        if pid not in out or ver > out[pid].version:
            out[pid] = p
    return list(out.values())


# ---------------------------------------------------------------- 3. scoring and the batch window

def score(title: str, summary: str) -> tuple[int, list[str]]:
    """Each keyword counts once (its weight), doubled when it appears in the title. Whole words only."""
    total, hit = 0, []
    for label, rx, w in _COMPILED:
        in_title = bool(rx.search(title or ""))
        if in_title or rx.search(summary or ""):
            total += w * (2 if in_title else 1)
            hit.append(label)
    return total, hit


def _eastern():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/New_York")
    except Exception:                                            # Windows without tzdata
        return timezone(timedelta(hours=-5))


def batch_start(latest: datetime) -> datetime:
    """The arXiv submission cut-off (14:00 US Eastern, Monday to Friday) at or before `latest`.
    Papers submitted from that cut-off on are one announcement batch; Friday's cut-off covers the weekend."""
    et = latest.astimezone(_eastern())
    cand = et.replace(hour=14, minute=0, second=0, microsecond=0)
    if cand > et:
        cand -= timedelta(days=1)
    while cand.weekday() >= 5:                                   # Saturday / Sunday: no cut-off
        cand -= timedelta(days=1)
    return cand.astimezone(timezone.utc)


def latest_batch(papers: list[Paper]) -> tuple[list[Paper], str]:
    """The papers of the newest announcement batch, scored and sorted, and the batch's start (ISO)."""
    times = [(_parse_iso(p.published), p) for p in papers]
    times = [(t, p) for t, p in times if t is not None]
    if not times:
        return [], ""
    start = batch_start(max(t for t, _ in times))
    batch = [p for t, p in times if t >= start]
    for p in batch:
        p.score, p.matched = score(p.title, p.summary)
    batch = [p for p in batch if p.score > 0]
    batch.sort(key=lambda p: (-p.score, p.id))
    return batch, _iso(start)


# ---------------------------------------------------------------- the radar's own store

class RadarStore:
    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(
                "CREATE TABLE IF NOT EXISTS papers (id TEXT PRIMARY KEY, version INTEGER, title TEXT, url TEXT, "
                "score INTEGER, matched TEXT, batch TEXT, published TEXT, learned INTEGER NOT NULL DEFAULT 0, "
                "idea TEXT NOT NULL DEFAULT '', why TEXT NOT NULL DEFAULT '', test TEXT NOT NULL DEFAULT '', "
                "skill TEXT NOT NULL DEFAULT '', gap INTEGER, book TEXT NOT NULL DEFAULT '', seen_at TEXT);"
                "CREATE TABLE IF NOT EXISTS counters (day TEXT, name TEXT, n INTEGER, PRIMARY KEY (day, name));"
                "CREATE TABLE IF NOT EXISTS reviews (paper TEXT, stage INTEGER, due TEXT, done INTEGER NOT NULL "
                "DEFAULT 0, PRIMARY KEY (paper, stage));"
                "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);")
            self._db.commit()

    def _q(self, sql, args=(), fetch=None):
        with self._lock:
            cur = self._db.execute(sql, args)
            if fetch == "one":
                return cur.fetchone()
            if fetch == "all":
                return cur.fetchall()
            self._db.commit()
            return None

    def count(self, name: str, day: str | None = None) -> int:
        r = self._q("SELECT n FROM counters WHERE day=? AND name=?", (day or _day(), name), "one")
        return int(r["n"]) if r else 0

    def bump(self, name: str) -> int:
        self._q("INSERT INTO counters(day, name, n) VALUES(?,?,1) ON CONFLICT(day, name) DO UPDATE SET n = n + 1",
                (_day(), name))
        return self.count(name)

    def get_meta(self, key: str) -> str:
        r = self._q("SELECT value FROM meta WHERE key=?", (key,), "one")
        return r["value"] if r else ""

    def set_meta(self, key: str, value: str) -> None:
        self._q("INSERT OR REPLACE INTO meta(key, value) VALUES(?,?)", (key, value))

    def known(self, pid: str) -> dict | None:
        r = self._q("SELECT * FROM papers WHERE id=?", (pid,), "one")
        return dict(r) if r else None

    def upsert(self, p: Paper, batch: str) -> None:
        if self.known(p.id):
            self._q("UPDATE papers SET version=MAX(version, ?), title=?, score=?, matched=? WHERE id=?",
                    (p.version, p.title, p.score, json.dumps(p.matched), p.id))
            return
        self._q("INSERT INTO papers(id, version, title, url, score, matched, batch, published, seen_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)", (p.id, p.version, p.title, p.url, p.score, json.dumps(p.matched),
                                              batch, p.published, _iso(_now())))

    def mark(self, pid: str, **kw) -> None:
        cols = ", ".join(f"{k}=?" for k in kw)
        self._q(f"UPDATE papers SET {cols} WHERE id=?", (*kw.values(), pid))

    def last_batch(self) -> str:
        r = self._q("SELECT MAX(batch) AS b FROM papers", fetch="one")
        return (r["b"] or "") if r else ""

    def top(self, batch: str, k: int = TOP_SHOWN) -> list[dict]:
        rows = self._q("SELECT * FROM papers WHERE batch=? ORDER BY score DESC, id LIMIT ?", (batch, k), "all") or []
        return [dict(r) for r in rows]

    def schedule_reviews(self, pid: str, now: datetime) -> None:
        for i, d in enumerate(REVIEW_DAYS):
            self._q("INSERT OR IGNORE INTO reviews(paper, stage, due) VALUES(?,?,?)",
                    (pid, i, _iso(now + timedelta(days=d))))

    def due_reviews(self, now: datetime) -> list[dict]:
        rows = self._q("SELECT reviews.paper, reviews.stage, papers.title, papers.url, papers.idea FROM reviews "
                       "JOIN papers ON papers.id = reviews.paper WHERE reviews.done=0 AND reviews.due<=? "
                       "ORDER BY reviews.due", (_iso(now),), "all") or []
        return [dict(r) for r in rows]

    def review_done(self, pid: str, stage: int) -> None:
        self._q("UPDATE reviews SET done=1 WHERE paper=? AND stage=?", (pid, stage))


# ---------------------------------------------------------------- 4/5. the radar

_LEARN_SYSTEM = (
    "You are Othman, a calibrated AI agent. Below are arXiv PREPRINTS (not peer reviewed: claims, not facts) and the "
    "TESTED skills you already have. For each paper write, in short Palestinian Arabic: the idea, why it matters to "
    "us (calibration, abstention, uncertainty, forecasting, agents, tool use, memory), and one small thing we could "
    "test. Never present a claim as a fact. Set conflicts_with to the names of TESTED skills the paper clearly "
    "contradicts, else []. Answer ONLY with JSON: {\"papers\": [{\"id\": \"...\", \"idea_ar\": \"...\", "
    "\"why_ar\": \"...\", \"test_ar\": \"...\", \"conflicts_with\": []}]}")

_STAGE_AR = {0: "بعد 3 أيام", 1: "بعد أسبوع", 2: "بعد شهر"}


class Radar:
    def __init__(self, store: RadarStore, *, switch, gaps, skills, library=None, model=None, data_dir: Path,
                 fetcher: ArxivFetcher | None = None, clock=_now, daily_calls: int | None = None,
                 daily_papers: int = DAILY_PAPERS):
        self.store, self.switch, self.gaps, self.skills = store, switch, gaps, skills
        self.library, self.model, self.clock = library, model, clock
        self.fetcher = fetcher or ArxivFetcher()
        self.data_dir = Path(data_dir)
        from .learning import DAILY_CALLS
        self.daily_calls = DAILY_CALLS if daily_calls is None else daily_calls
        self.daily_papers = daily_papers

    # ------------------------------------------------ the one request a day
    def fetch_batch(self) -> tuple[list[Paper], str]:
        if self.store.count("requests") >= DAILY_REQUESTS:
            raise RadarError("daily request limit reached")
        last = _parse_iso(self.store.get_meta("last_request"))
        if last is not None:                                     # 3 s between requests, across restarts too
            wait = MIN_GAP_SECONDS - (self.clock() - last).total_seconds()
            if wait > 0:
                self.fetcher.sleep(wait)
        self.store.bump("requests")
        self.store.set_meta("last_request", _iso(self.clock()))
        raw = self.fetcher.get(query_url())
        return latest_batch(parse_feed(raw))

    # ------------------------------------------------ the daily run
    def run_daily(self) -> dict:
        """One radar run. Returns {"did": ..., "text": digest or ""}. Never raises for an ordinary stop."""
        if not self.switch.on():
            return {"did": "off", "text": ""}                    # /learning off stops the radar too
        if self.store.count("runs") >= 1:
            return {"did": "already_ran", "text": ""}
        try:
            batch, start = self.fetch_batch()
        except RadarError as e:
            log.info("radar: no fetch today (%s)", e)
            return {"did": "fetch_failed", "why": str(e), "text": ""}
        self.store.bump("runs")
        if not batch:
            return {"did": "empty", "text": ""}
        for p in batch:
            self.store.upsert(p, start)
            self._save_meta(p)
        fresh = [p for p in batch if not (self.store.known(p.id) or {}).get("learned")]
        picked = fresh[: max(0, self.daily_papers - self.store.count("learned"))]
        learned = self._learn(picked) if picked else []
        reviews = self.store.due_reviews(self.clock())
        for r in reviews:
            self.store.review_done(r["paper"], r["stage"])
        return {"did": "ran", "batch": start, "scanned": len(batch), "learned": [x["id"] for x in learned],
                "text": self.digest(len(batch), start, learned, reviews)}

    def run_task(self, task, ctx) -> tuple[str, float | None, dict]:
        """TaskWorker hook (kind "radar"): the digest is the task result; an empty result sends nothing."""
        ctx.step("radar")
        r = self.run_daily()
        text = r.pop("text", "")
        return text, None, r

    # ------------------------------------------------ knowledge
    def _save_meta(self, p: Paper) -> None:
        d = self.data_dir / "radar" / "papers"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{p.id.replace('/', '_')}.json").write_text(json.dumps(p.to_dict(), ensure_ascii=False, indent=1),
                                                          encoding="utf-8")

    def _save_source(self, p: Paper) -> str:
        """The paper as a library source, source_kind="preprint" (capped at 0.70 wherever it is used)."""
        if self.library is None:
            return ""
        from .books import BookError
        self._rotate_sources()
        body = (f"# {p.title}\n\n"
                f"Preprint (not peer reviewed): {p.url}\n"
                f"arXiv id: {p.id} (v{p.version}), submitted {p.published}\n"
                f"Authors: {', '.join(p.authors)}\n\n"
                f"## Abstract\n\n{p.summary}\n")
        try:
            meta = self.library.add_text(p.title, body, origin="radar", filename=f"arxiv-{p.id.replace('/', '_')}.md",
                                         source_kind="preprint", source_url=p.url)
            return meta.id
        except BookError as e:
            log.info("radar: paper %s not added to the library (%s)", p.id, e)
            return ""

    def _rotate_sources(self) -> None:
        try:
            mine = [b for b in self.library.list() if b.source_kind == "preprint" and b.added_by == "radar"]
            for b in mine[: max(0, len(mine) - MAX_LIBRARY_SOURCES + 1)]:   # oldest first (list is by added_at)
                self.library.delete(b.id)
        except Exception as e:
            log.info("radar: rotation skipped (%s)", type(e).__name__)

    # ------------------------------------------------ learning
    def _calls_left(self) -> bool:
        return self.gaps.count("calls") < self.daily_calls

    def _model(self):
        from .roles import unwrap
        return unwrap(self.model)                                # the routine model: never a strong / paid route

    def _summaries(self, picked: list[Paper], tested) -> dict:
        if self.model is None or not self._calls_left() or not self.switch.on():
            return {}
        self.gaps.bump("calls")                                  # one call for all of today's papers
        user = json.dumps({"papers": [{"id": p.id, "title": p.title, "abstract": p.summary[:1500]} for p in picked],
                           "tested_skills": [{"name": s.name, "problem": s.problem[:300]} for s in tested]},
                          ensure_ascii=False)
        try:
            raw = self._model().complete_json(_LEARN_SYSTEM, user, max_tokens=1400, temperature=0)
            out = json.loads(raw)
        except Exception as e:
            log.info("radar: summary failed (%s)", type(e).__name__)
            return {}
        return {str(x.get("id")): x for x in (out.get("papers") or []) if isinstance(x, dict)}

    def _learn(self, picked: list[Paper]) -> list[dict]:
        from . import skills as sk
        tested = [s for s in self.skills.list() if s.status == sk.TESTED]
        by_name = {s.name: s for s in tested} | {s.id: s for s in tested}
        notes = self._summaries(picked, tested)
        done = []
        for p in picked:
            if not self.switch.on():
                break
            n = notes.get(p.id, {})
            idea, why, test = (_clean(n.get(k, ""))[:500] for k in ("idea_ar", "why_ar", "test_ar"))
            book = self._save_source(p)
            conflicts = [by_name[c] for c in (n.get("conflicts_with") or []) if c in by_name]
            item = {"id": p.id, "title": p.title, "url": p.url, "score": p.score, "idea": idea, "why": why,
                    "test": test, "skill": "", "gap": None}
            if conflicts:
                # contradicts a TESTED skill: a gap to learn from, and nothing is changed
                s = conflicts[0]
                g = self.gaps.add("radar", f"preprint {p.id} contradicts the tested skill {s.name}: {p.title}",
                                  {"arxiv": p.id, "url": p.url, "skill": s.id, "book": book})
                item["gap"] = g.id if g else None
                item["conflict"] = s.name
            else:
                skill = sk.Skill(
                    name=f"radar-{p.id.replace('/', '-')}", problem=p.title,
                    steps=[x for x in (f"الفكرة: {idea}" if idea else "", f"ليش بتهمّنا: {why}" if why else "",
                                       f"شو منختبر: {test}" if test else "",
                                       f"المصدر: بحث أولي لسا ما انراجع {p.url}") if x],
                    code="", origin="task", worked_when="",
                    tags=["radar", "preprint", f"arxiv:{p.id}"[:40]])
                self.skills.save(skill)                          # LEARNED (no code): never used in answers
                item["skill"] = skill.id
            self.store.mark(p.id, learned=1, idea=idea, why=why, test=test, skill=item["skill"],
                            gap=item["gap"], book=book)
            self.store.schedule_reviews(p.id, self.clock())
            self.store.bump("learned")
            done.append(item)
        return done

    # ------------------------------------------------ messages (Palestinian Arabic, one item per line)
    def digest(self, scanned: int, start: str, learned: list[dict], reviews: list[dict]) -> str:
        day = start[:10] if start else _day(self.clock())
        lines = [f"📡 رادار الذكاء الاصطناعي، دفعة arXiv من {day}",
                 f"فحصت {scanned} بحث بيخصّنا."]
        if learned:
            lines.append(f"أعلى {len(learned)} اليوم:")
        for i, x in enumerate(learned, 1):
            lines.append(f"{i}. {x['title']} ({x['score']} نقطة)")
            if x["idea"]:
                lines.append(f"الفكرة: {x['idea']}")
            if x["why"]:
                lines.append(f"ليش بتهمّنا: {x['why']}")
            if x["test"]:
                lines.append(f"شو منختبر: {x['test']}")
            if not (x["idea"] or x["why"] or x["test"]):
                lines.append("الملخّص ما انكتب اليوم (خلص حد طلبات النموذج)، بس البحث انحفظ.")
            lines.append(x["url"])
            if x.get("conflict"):
                lines.append(f"بيتعارض مع مهارتي المختبرة {x['conflict']}، فعملت فجوة تعلّم #{x['gap']} وما غيّرت إشي.")
            else:
                lines.append("حالتها: معرفة بس، ما بستعملها قبل ما تنجح باختبار من البنك.")
        if reviews:
            lines.append("للمراجعة اليوم:")
            for r in reviews:
                lines.append(f"{r['title']} ({_STAGE_AR.get(r['stage'], '')})")
                if r.get("idea"):
                    lines.append(f"الفكرة: {r['idea']}")
                lines.append(r["url"])
        lines.append("تذكير: هاي أبحاث أولية لسا ما انراجعت، وأعلى ثقة بعطيها منها 70%.")
        return "\n".join(lines)

    def top_text(self, k: int = TOP_SHOWN) -> str:
        """/radar: the top of the latest batch from what is already saved. Read-only: no fetch, no model call."""
        batch = self.store.last_batch()
        rows = self.store.top(batch, k) if batch else []
        if not rows:
            return ("📡 لسا ما في دفعة من الرادار.\n"
                    "الرادار بيشتغل مرة باليوم بعد نشر arXiv، ولما التعلّم الذاتي شغّال (/learning on).")
        lines = [f"📡 أعلى {len(rows)} من آخر دفعة arXiv ({batch[:10]}):"]
        for i, r in enumerate(rows, 1):
            lines.append(f"{i}. {r['title']}")
            lines.append(f"النقاط: {r['score']} ({'، '.join(json.loads(r['matched'] or '[]'))})")
            if r.get("idea"):
                lines.append(f"الفكرة: {r['idea']}")
            lines.append(r["url"])
        lines.append("هاي أبحاث أولية لسا ما انراجعت.")
        return "\n".join(lines)


# ---------------------------------------------------------------- 7. the daily scheduled task

def ensure_daily_task(tasks, *, lang: str = "ar"):
    """One recurring task (fixed id, so two hosts never make two). Returns the task."""
    from .tasks import TaskError
    t = tasks.get(TASK_ID)
    if t is not None:
        return t                                                 # canceled by the owner stays canceled
    try:
        return tasks.add("radar", "رادار الذكاء الاصطناعي اليومي (arXiv)", lang=lang, created_by="system",
                         schedule={"type": "daily", "time": TASK_TIME}, notify=True, task_id=TASK_ID,
                         max_runtime=600)
    except TaskError as e:
        log.info("radar: daily task not created (%s)", e)
        return None


def default_path(env=None) -> Path:
    from .paths import app_data_dir
    return app_data_dir(env) / "radar.sqlite3"
