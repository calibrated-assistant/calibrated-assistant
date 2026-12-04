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
from .telegram_bot import scrub, _SECRET_SHAPES

MAX_FACT, MAX_TOPIC = 2000, 80
MAX_NOTES = 2000

_ID = re.compile(r"^[a-z]+-\d{1,10}$")


class NoteError(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def refuse_secrets(text: str) -> str:
    """Reject (don't silently store) anything shaped like a token or key."""
    s = str(text or "")
    if _SECRET_SHAPES.search(s):
        raise NoteError("refusing to store a secret-like string")
    return s


@dataclass
class Note:
    id: str
    fact: str
    topic: str
    origin: str
    created_at: str
    updated_at: str

    def to_dict(self) -> dict:
        return asdict(self)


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
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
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

    def add(self, fact: str, *, topic: str = "", origin: str = "claude") -> Note:
        fact = refuse_secrets(fact).strip()
        topic = refuse_secrets(topic or "").strip()[:MAX_TOPIC]
        if not (2 <= len(fact) <= MAX_FACT):
            raise NoteError(f"fact must be 2-{MAX_FACT} characters")
        if self.count() >= MAX_NOTES:
            raise NoteError("notebook is full")
        now = utc_now()
        note = Note(self._new_id(topic), fact, topic, origin or "claude", now, now)
        self._run("INSERT INTO notes(id,fact,topic,origin,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                  (note.id, note.fact, note.topic, note.origin, note.created_at, note.updated_at))
        return note

    def update(self, note_id: str, *, fact: str | None = None, topic: str | None = None) -> Note:
        note = self.get(note_id)
        if note is None:
            raise NoteError("unknown_note")
        if fact is not None:
            fact = refuse_secrets(fact).strip()
            if not (2 <= len(fact) <= MAX_FACT):
                raise NoteError(f"fact must be 2-{MAX_FACT} characters")
            note.fact = fact
        if topic is not None:
            note.topic = refuse_secrets(topic).strip()[:MAX_TOPIC]
        note.updated_at = utc_now()
        self._run("UPDATE notes SET fact=?, topic=?, updated_at=? WHERE id=?",
                  (note.fact, note.topic, note.updated_at, note.id))
        return note

    def forget(self, note_id: str) -> Note:
        note = self.get(note_id)
        if note is None:
            raise NoteError("unknown_note")
        self._run("DELETE FROM notes WHERE id=?", (note_id,))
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
        """Store a note exactly as another device sent it (sync). Secrets are still refused."""
        refuse_secrets(note.fact)
        refuse_secrets(note.topic or "")
        self._run("INSERT OR REPLACE INTO notes(id,fact,topic,origin,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                  (note.id, note.fact[:MAX_FACT], (note.topic or "")[:MAX_TOPIC], note.origin or "claude",
                   note.created_at, note.updated_at))
        return note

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
        line = scrub(json.dumps(rec, ensure_ascii=False, default=str))
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        return json.loads(line)
