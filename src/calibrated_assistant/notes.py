"""A small local notebook of facts the owner (or Claude) asked Othman to remember.

Separate from calibration memory (which only stores scored yes/no outcomes). Facts are
tagged with an origin and a timestamp, written to an append-only audit log, and never
include secret-shaped strings. Everything stays on this machine.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import threading
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from .paths import ensure_dir

MAX_FACT, MAX_TOPIC = 2000, 80
MAX_NOTES = 2000
MAX_CITES = 80

# arXiv ids look like YYMM.NNNNN or YYMM.NNNNNN, optionally with a version (v1, v2, …).
# The year is two digits; 91xx–99xx are 1991–1999, 00xx–90xx are 2000–2090.
_ARXIV = re.compile(r"(?i)(?:arxiv\s*[:/]?\s*)?((?:9[1-9]|[0-8]\d)\d{2}\.\d{4,5})(?:v\d+)?")
# Claude's current habit: "... (ReAct, arXiv 2210.03629, §3)" — also accept "arXiv:2210.03629".
_CLAUDE_MARK = re.compile(r"استنتاج\s*كلود|claude'?s?\s+(inference|conclusion|guess)|model[- ]written", re.I)

_ID = re.compile(r"^[a-z]+-\d{1,10}$")


class NoteError(RuntimeError):
    def __init__(self, message: str, *, kind: str = ""):
        self.kind = kind                 # the policy's secret kind when a secret was refused
        super().__init__(message)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def refuse_secrets(text: str) -> str:
    """Reject (never silently store) passwords, card numbers, keys and tokens. The policy says which and why."""
    from . import policy
    try:
        return policy.refuse(text)
    except policy.SecretRefused as e:
        raise NoteError(f"refusing to store a secret-like string ({e.kind})", kind=e.kind) from None


@dataclass
class Note:
    id: str
    fact: str
    topic: str
    origin: str
    created_at: str
    updated_at: str
    cites: str = ""                # library source id this fact is linked to, or ""

    def to_dict(self) -> dict:
        d = asdict(self)
        d["counts_as_evidence"] = bool(self.cites)
        return d


class Notes:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        if str(self.path) != ":memory:":
            ensure_dir(self.path.parent)
        self._db = sqlite3.connect(self.path if str(self.path) != ":memory:" else ":memory:",
                                   check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS notes ("
                "id TEXT PRIMARY KEY, fact TEXT NOT NULL, topic TEXT, origin TEXT NOT NULL,"
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, cites TEXT NOT NULL DEFAULT '')")
            # when a fact changes, its previous value and the date of the change are kept here
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS note_history ("
                "note_id TEXT NOT NULL, old_fact TEXT NOT NULL, old_topic TEXT, changed_at TEXT NOT NULL,"
                "changed_by TEXT NOT NULL DEFAULT '')")
            cols = {r[1] for r in self._db.execute("PRAGMA table_info(notes)").fetchall()}
            if "cites" not in cols:
                self._db.execute("ALTER TABLE notes ADD COLUMN cites TEXT NOT NULL DEFAULT ''")
            self._db.commit()
        if str(self.path) != ":memory:":
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        self._seq = 0

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _run(self, sql, args=(), fetch=None):
        with self._lock:
            cur = self._db.execute(sql, args)
            if fetch == "one":
                return cur.fetchone()
            if fetch == "all":
                return cur.fetchall()
            self._db.commit()
            return None

    def _new_id(self, topic: str) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", (topic or "note").casefold())[:16].strip("-") or "note"
        self._seq += 1
        n = int(datetime.now(timezone.utc).timestamp()) + self._seq
        return f"{slug}-{n}{secrets.token_hex(2)}"

    def add(self, fact: str, *, topic: str = "", origin: str = "claude",
            cites: str = "", library=None) -> Note:
        fact = refuse_secrets(fact).strip()
        topic = refuse_secrets(topic or "").strip()[:MAX_TOPIC]
        if not (2 <= len(fact) <= MAX_FACT):
            raise NoteError(f"fact must be 2-{MAX_FACT} characters")
        if self.count() >= MAX_NOTES:
            raise NoteError("notebook is full")
        now = utc_now()
        note = Note(self._new_id(topic), fact, topic, origin or "claude", now, now,
                    cites=resolve_cites(fact, cites, library=library))
        self._run("INSERT INTO notes(id,fact,topic,origin,created_at,updated_at,cites) VALUES(?,?,?,?,?,?,?)",
                  (note.id, note.fact, note.topic, note.origin, note.created_at, note.updated_at, note.cites))
        return note

    def update(self, note_id: str, *, fact: str | None = None, topic: str | None = None,
               cites: str | None = None, library=None, by: str = "") -> Note:
        note = self.get(note_id)
        if note is None:
            raise NoteError("unknown_note")
        old_fact, old_topic = note.fact, note.topic
        if fact is not None:
            fact = refuse_secrets(fact).strip()
            if not (2 <= len(fact) <= MAX_FACT):
                raise NoteError(f"fact must be 2-{MAX_FACT} characters")
            note.fact = fact
        if topic is not None:
            note.topic = refuse_secrets(topic).strip()[:MAX_TOPIC]
        if fact is not None or cites is not None:
            note.cites = resolve_cites(note.fact, "" if cites is None else cites, library=library)
        note.updated_at = utc_now()
        if note.fact != old_fact or note.topic != old_topic:
            self._run("INSERT INTO note_history(note_id,old_fact,old_topic,changed_at,changed_by) VALUES(?,?,?,?,?)",
                      (note.id, old_fact, old_topic, note.updated_at, by or note.origin))
        self._run("UPDATE notes SET fact=?, topic=?, updated_at=?, cites=? WHERE id=?",
                  (note.fact, note.topic, note.updated_at, note.cites, note.id))
        return note

    def history(self, note_id: str) -> list[dict]:
        """Earlier values of a fact, oldest first: [{old_fact, old_topic, changed_at, changed_by}]."""
        rows = self._run("SELECT old_fact, old_topic, changed_at, changed_by FROM note_history WHERE note_id=? "
                         "ORDER BY changed_at, rowid", (note_id,), fetch="all") or []
        return [dict(r) for r in rows]

    def forget(self, note_id: str) -> Note:
        note = self.get(note_id)
        if note is None:
            raise NoteError("unknown_note")
        self._run("DELETE FROM notes WHERE id=?", (note_id,))
        self._run("DELETE FROM note_history WHERE note_id=?", (note_id,))      # forgotten means gone, history too
        return note

    def get(self, note_id: str) -> Note | None:
        r = self._run("SELECT * FROM notes WHERE id=?", (note_id,), fetch="one")
        return Note(**dict(r)) if r else None

    def list(self, *, topic: str | None = None, limit: int = 200) -> list[Note]:
        if topic:
            rows = self._run("SELECT * FROM notes WHERE topic=? ORDER BY updated_at DESC LIMIT ?",
                             (topic, int(limit)), fetch="all") or []
        else:
            rows = self._run("SELECT * FROM notes ORDER BY updated_at DESC LIMIT ?",
                             (int(limit),), fetch="all") or []
        return [Note(**dict(r)) for r in rows]

    def count(self) -> int:
        r = self._run("SELECT COUNT(*) n FROM notes", fetch="one")
        return int(r["n"] if r else 0)

    def upsert(self, note: Note) -> Note:
        """Store a note exactly as another device sent it (sync). Secrets are still refused. The cites link is kept."""
        refuse_secrets(note.fact)
        refuse_secrets(note.topic or "")
        self._run("INSERT OR REPLACE INTO notes(id,fact,topic,origin,created_at,updated_at,cites) VALUES(?,?,?,?,?,?,?)",
                  (note.id, note.fact[:MAX_FACT], (note.topic or "")[:MAX_TOPIC], note.origin or "claude",
                   note.created_at, note.updated_at, (note.cites or "")[:MAX_CITES]))
        return note

    def backfill_cites(self, library=None) -> dict:
        """Link existing facts that cite a real library source (by arXiv id, source id or title). Idempotent."""
        linked = already = skipped = 0
        for n in self.list(limit=MAX_NOTES):
            if n.cites:
                # keep a still-valid link; drop one whose source was removed
                if library is not None and library.get(n.cites) is not None:
                    already += 1
                    continue
            new = resolve_cites(n.fact, "", library=library)
            if new == n.cites:
                skipped += 1
                continue
            self._run("UPDATE notes SET cites=? WHERE id=?", (new, n.id))
            linked += 1
        return {"linked": linked, "already_linked": already, "unlinked": skipped, "total": self.count()}

    def delete_if_present(self, note_id: str) -> bool:
        if self.get(note_id) is None:
            return False
        self._run("DELETE FROM notes WHERE id=?", (note_id,))
        return True

    def search(self, query: str, *, k: int = 5, min_overlap: int = 1) -> list[Note]:
        """Tiny lexical overlap; enough for a handful of facts. Empty query -> []."""
        from .books import tokens
        q = set(tokens(query))
        if not q:
            return []
        scored = []
        for n in self.list(limit=MAX_NOTES):
            words = set(tokens(n.fact + " " + (n.topic or "")))
            overlap = len(q & words)
            if overlap >= max(1, min_overlap):
                scored.append((overlap, n))
        scored.sort(key=lambda x: -x[0])
        return [n for _, n in scored[:k]]


class AuditLog:
    """Append-only JSONL. One line per write. Secret-shaped values are scrubbed."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        ensure_dir(self.path.parent)

    def append(self, action: str, *, origin: str, **fields) -> dict:
        rec = {"t": utc_now(), "action": action, "origin": origin}
        rec.update(fields)
        from .telegram_bot import scrub
        line = scrub(json.dumps(rec, ensure_ascii=False, default=str))
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        return json.loads(line)


def is_inference_mark(text: str) -> bool:
    """True if the fact is marked as the assistant's own inference, not a claim from a paper."""
    return bool(_CLAUDE_MARK.search(text or ""))


def arxiv_ids(text: str) -> list[str]:
    """arXiv identifiers mentioned in `text`, without the version suffix, in the order they appear."""
    seen, out = set(), []
    for m in _ARXIV.finditer(text or ""):
        aid = m.group(1)
        if aid not in seen:
            seen.add(aid)
            out.append(aid)
    return out


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").casefold()).strip()


def find_cited_source(text: str, library=None, *, explicit: str = "") -> str:
    """Return the id of a file/url library source this fact cites, or "" if none can be resolved.

    Order: an explicit source id that is present and is file/url; then an arXiv id found in the fact
    (or in a source's title, filename or url); then a distinctive title mentioned in the fact.
    A fact marked «استنتاج كلود» never links, even if it also names a paper.
    """
    if library is None or is_inference_mark(text):
        return ""

    from .books import REAL_SOURCE_KINDS
    def ok(b) -> bool:
        return (b.source_kind or "file") in REAL_SOURCE_KINDS

    books = [b for b in library.list() if ok(b)]
    if not books:
        return ""
    if explicit:
        sid = explicit.strip()
        if sid.startswith("note:"):
            sid = sid[5:]
        b = library.get(sid)
        return b.id if b is not None and ok(b) else ""

    ids_in_fact = arxiv_ids(text)
    if ids_in_fact:
        for aid in ids_in_fact:
            for b in books:
                hay = " ".join((b.title, b.filename, b.source_url or "", b.id))
                if aid in arxiv_ids(hay) or aid in hay:
                    return b.id
        return ""   # named an arXiv paper that is not in the library: do not fall through to a loose title

    fact_n = _norm(text)
    if len(fact_n) < 8:
        return ""
    hits = []
    for b in books:
        # drop trailing "arxiv 2210 03629" so a fact that names the paper without the number still matches
        title_n = _norm(_ARXIV.sub("", b.title))
        # a short or generic title ("survey", "react") is too easy to match by accident
        if len(title_n) < 16:
            continue
        if title_n and title_n in fact_n:
            hits.append(b.id)
    return hits[0] if len(hits) == 1 else ""


def resolve_cites(fact: str, explicit: str, *, library=None) -> str:
    """Validate an explicit id, otherwise parse the fact. Unknown or missing sources become ''."""
    return find_cited_source(fact, library, explicit=explicit or "")


def note_basis(note: Note, library=None) -> str:
    """'file'/'url' when the fact is linked to a real library source that is still present; otherwise 'note'."""
    from .books import REAL_SOURCE_KINDS
    if not note.cites or library is None:
        return "note"
    b = library.get(note.cites)
    if b is None or (b.source_kind or "file") not in REAL_SOURCE_KINDS:
        return "note"
    return b.source_kind or "file"
