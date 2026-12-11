"""arXiv lookup (owner's request, 11 Dec 2026): check a citation by its arXiv id before it is trusted or added.

Why: Othman wrote arXiv ids from the model's memory and mixed two papers up (HTC under MAST's id), and he had no way
to check a paper by its id, so he could only mark new sources «غير متحقق». This module looks the ids up.

1. Source. The same single site and the same safety as the AI radar (ai_radar.ArxivFetcher): export.arxiv.org's
   query API only, GET over https, no keys, no cookies, no redirects, 2 MB cap, unsafe XML refused, 3 s between
   requests. arxiv.org/abs links are kept for citation and never fetched.
2. Budget. At most LOOKUP_DAILY requests a day (counted on disk in the radar's store, apart from the radar's own one
   request), up to BATCH ids in one request. Nothing here calls a model.
3. Verdict, per id:
   * bad_id     the text is not an arXiv id
   * not_found  arXiv has no paper with that id
   * found      the paper exists; no title was claimed, so there is nothing to compare
   * verified   the claimed title matches the real one (and the year, when one was claimed)
   * mismatch   the id exists but the claimed title or year belongs to another paper; the real title is shown
4. Library. Only a found or verified paper may be added, as source_kind="preprint" (a claim, capped at 0.70 like
   every radar paper), added_by "lookup", with its arxiv.org/abs link. The radar's rotation never removes these.
   Adding is an owner command only; nothing is added on its own.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from urllib.parse import urlencode

from .ai_radar import API_HOST, API_PATH, ArxivFetcher, Paper, RadarError, RadarStore, parse_feed

LOOKUP_DAILY = 20                 # requests a day, apart from the radar's one
BATCH = 10                        # ids in one request
TITLE_OK = 0.90                   # SequenceMatcher ratio on normalized titles

_NEW_ID = re.compile(r"^(\d{4}\.\d{4,5})(?:v\d+)?$")
_OLD_ID = re.compile(r"^([a-z\-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?$")
_PREFIX = re.compile(r"^(?:https?://(?:www\.|export\.)?arxiv\.org/(?:abs|pdf)/|arxiv:\s*)", re.I)
_YEAR = re.compile(r"^(?:19|20)\d{2}$")


def normalize_id(text: str) -> str | None:
    """'arXiv:1706.04599v2', 'https://arxiv.org/abs/1706.04599' or '1706.04599' -> '1706.04599'; else None."""
    s = _PREFIX.sub("", (text or "").strip()).strip().removesuffix(".pdf").rstrip("/")
    for rx in (_NEW_ID, _OLD_ID):
        m = rx.match(s)
        if m:
            return m.group(1)
    return None


def lookup_url(ids: list[str]) -> str:
    q = {"id_list": ",".join(ids), "start": 0, "max_results": len(ids)}
    return f"https://{API_HOST}{API_PATH}?" + urlencode(q)


def _norm_title(t: str) -> str:
    t = unicodedata.normalize("NFKC", t or "").lower()
    t = re.sub(r"[‐-―\-]", " ", t)                     # all dashes, including the non-breaking one
    t = re.sub(r"[^\w\s]", " ", t)
    return " ".join(t.split())


def title_similarity(claimed: str, real: str) -> float:
    """Best ratio of the claimed title against the real title or its short name (the part before a colon)."""
    c = _norm_title(claimed)
    if not c:
        return 0.0
    heads = {_norm_title(real), _norm_title(real.split(":", 1)[0])}
    return max(SequenceMatcher(None, c, h).ratio() for h in heads if h)


@dataclass
class Check:
    id: str                                   # as given by the user when it is not an id
    status: str                               # bad_id | not_found | found | verified | mismatch
    claimed_title: str = ""
    claimed_year: str = ""
    title: str = ""                           # the real title on arXiv
    authors: list[str] = field(default_factory=list)
    year: str = ""                            # year of the first version
    similarity: float | None = None
    notes: list[str] = field(default_factory=list)
    paper: Paper | None = None

    @property
    def url(self) -> str:
        return f"https://arxiv.org/abs/{self.id}" if self.paper else ""

    @property
    def addable(self) -> bool:
        return self.status in ("found", "verified")

    def to_dict(self) -> dict:
        return {"id": self.id, "status": self.status, "claimed_title": self.claimed_title,
                "claimed_year": self.claimed_year, "title": self.title, "authors": self.authors, "year": self.year,
                "similarity": self.similarity, "notes": self.notes, "url": self.url}


def judge(pid: str, paper: Paper | None, claimed_title: str = "", claimed_year: str = "") -> Check:
    c = Check(id=pid, status="not_found", claimed_title=(claimed_title or "").strip(),
              claimed_year=(claimed_year or "").strip())
    if paper is None:
        return c
    c.paper, c.title, c.authors, c.year = paper, paper.title, list(paper.authors), (paper.published or "")[:4]
    c.status = "found"
    if c.claimed_title:
        c.similarity = round(title_similarity(c.claimed_title, paper.title), 3)
        if c.similarity < TITLE_OK:
            c.status = "mismatch"
            c.notes.append("title")
        else:
            c.status = "verified"
    if c.claimed_year and c.year and c.claimed_year != c.year:
        c.status = "mismatch"
        c.notes.append("year")
    return c


def parse_request(text: str) -> list[tuple[str, str, str]]:
    """One citation a line or between ';': 'id', 'id | title' or 'id | title | year'. Bare ids may share a line."""
    out = []
    for line in re.split(r"[\n;]", text or ""):
        parts = [p.strip() for p in line.split("|")]
        if not parts or not parts[0]:
            continue
        if len(parts) == 1:
            out += [(tok, "", "") for tok in parts[0].replace(",", " ").split()]
            continue
        title = parts[1]
        year = parts[2] if len(parts) > 2 and _YEAR.match(parts[2]) else ""
        out.append((parts[0], title, year))
    return out


class Lookup:
    def __init__(self, store: RadarStore, *, fetcher: ArxivFetcher | None = None, daily: int = LOOKUP_DAILY):
        self.store, self.daily = store, daily
        self.fetcher = fetcher or ArxivFetcher()

    def left_today(self) -> int:
        return max(0, self.daily - self.store.count("lookups"))

    def _fetch(self, ids: list[str]) -> dict[str, Paper]:
        if self.store.count("lookups") >= self.daily:
            raise RadarError("daily lookup limit reached")
        self.store.bump("lookups")
        return {p.id: p for p in parse_feed(self.fetcher.get(lookup_url(ids)))}

    def check(self, items: list[tuple[str, str, str]]) -> list[Check]:
        """Look up (id, claimed title, claimed year) items. RadarError if the limit or the network stops it."""
        norm = [(normalize_id(i), i, t, y) for i, t, y in items]
        ids = list(dict.fromkeys(n for n, *_ in norm if n))
        found: dict[str, Paper] = {}
        for k in range(0, len(ids), BATCH):
            found.update(self._fetch(ids[k:k + BATCH]))
        out = []
        for n, raw, t, y in norm:
            out.append(Check(id=raw.strip(), status="bad_id") if n is None else judge(n, found.get(n), t, y))
        return out


def add_to_library(library, c: Check) -> str:
    """Add a found / verified paper as a preprint source. Returns the book id, or raises ValueError / BookError."""
    if not c.addable or c.paper is None:
        raise ValueError(f"not addable: {c.status}")
    p = c.paper
    for b in library.list():
        if b.source_url == p.url:
            return b.id                                          # already there: nothing new is written
    body = (f"# {p.title}\n\n"
            f"arXiv preprint (checked by id): {p.url}\n"
            f"arXiv id: {p.id} (v{p.version}), first submitted {p.published}\n"
            f"Authors: {', '.join(p.authors)}\n\n"
            f"## Abstract\n\n{p.summary}\n")
    meta = library.add_text(p.title, body, origin="lookup", filename=f"arxiv-{p.id.replace('/', '_')}.md",
                            source_kind="preprint", source_url=p.url)
    return meta.id


# ---------------------------------------------------------------- messages (Palestinian Arabic, one item per line)

_STATUS_AR = {"verified": "✅ متحقق", "found": "✅ موجود", "mismatch": "⚠️ مش مطابق", "not_found": "❌ مش موجود على arXiv",
              "bad_id": "❌ مش رقم arXiv"}


def report_ar(checks: list[Check], added: dict[str, str] | None = None) -> str:
    lines = []
    for c in checks:
        lines.append(f"{_STATUS_AR[c.status]}: {c.id}")
        if c.paper is not None:
            lines.append(f"العنوان الحقيقي: {c.title}")
            if c.authors:
                more = f" و{len(c.authors) - 3} غيرهم" if len(c.authors) > 3 else ""
                lines.append(f"المؤلفين: {', '.join(c.authors[:3])}{more}")
            lines.append(f"السنة: {c.year}")
        if "title" in c.notes:
            lines.append(f"العنوان اللي انكتب: {c.claimed_title} (تشابه {c.similarity:.0%})")
        if "year" in c.notes:
            lines.append(f"السنة اللي انكتبت: {c.claimed_year}")
        if added is not None and c.addable:
            lines.append(added.get(c.id, "ما انضاف للمكتبة"))
        if c.url:
            lines.append(c.url)
    return "\n".join(lines)
