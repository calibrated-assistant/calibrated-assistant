"""Optional shared knowledge store so Claude Desktop (on a PC) and the Telegram bot (on a server) see the same
sources, books and remembered facts.

Default: OFF (local-only). Nothing here runs unless OTHMAN_SYNC is set.

Design: an append-only event log
  * Every local write (add/remove a source, remember/update/forget a fact) becomes ONE immutable event file
    named  events/<utc-time>-<device>-<random>.json.gz. A writer only ever CREATES new files (never edits or
    deletes one), so two devices can write at the same time without clobbering each other.
  * Each device keeps a local copy (the normal SQLite library and notebook) and a small state file
    (which events it has applied, and the newest version it has seen for each record).
  * Pull-before-read: list the remote events, fetch the ones not applied yet, apply them.
    Push-after-write: send the new event right away; if offline it waits in a local outbox and goes on the next pull.
  * Merging is per record, last-writer-wins on (time, device, event id). A delete is a tombstone with a version, so an
    older update that arrives late cannot bring a deleted record back, and an older event can never overwrite a newer one.
    Every device ends up with the same state whatever order the events arrive in.

Backends (pluggable):
  * DirBackend   - a folder (tests, or any folder both sides can see)
  * GitHubBackend - a PRIVATE GitHub repository used only as a data store, via the REST contents API.
                    The token comes from the OTHMAN_SYNC_TOKEN environment variable and is never logged or stored.

Calibration memory (scored yes/no outcomes) is NOT synced: it is per-device and learns from resolved answers only.
Nothing here talks to Mizan.
"""
from __future__ import annotations

import base64
import gzip
import json
import logging
import os
import re
import secrets
import socket
import threading
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Protocol

import httpx

from .books import BookMeta, Library
from .notes import Note, NoteError, Notes
from .paths import app_data_dir, ensure_dir

log = logging.getLogger(__name__)

EVENT_DIR = "events"
SCHEMA = 1
KINDS = ("source.put", "source.del", "note.put", "note.del")
_NAME = re.compile(r"^events/\d{8}T\d{6}\d{6}Z-[a-z0-9-]{1,40}-[0-9a-f]{12}\.json\.gz$")
_TOKEN_SHAPE = re.compile(r"(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")


class SyncError(RuntimeError):
    pass


def _scrub(text) -> str:
    return _TOKEN_SHAPE.sub("[redacted]", str(text))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(dt: datetime) -> str:
    return dt.strftime("%Y%m%dT%H%M%S%fZ")


def _slug(s: str) -> str:
    return (re.sub(r"[^a-z0-9-]+", "-", (s or "").lower()).strip("-") or "device")[:40]


# ---------------------------------------------------------------- backends

class Backend(Protocol):
    def list(self) -> list[str]: ...
    def get(self, name: str) -> bytes: ...
    def put_new(self, name: str, data: bytes) -> bool: ...   # False if the name already exists


class DirBackend:
    """A plain folder. Create-only writes use O_EXCL, so a name is never overwritten."""

    def __init__(self, root: Path | str):
        self.root = Path(root)
        (self.root / EVENT_DIR).mkdir(parents=True, exist_ok=True)

    def list(self) -> list[str]:
        return sorted(f"{EVENT_DIR}/{p.name}" for p in (self.root / EVENT_DIR).glob("*.json.gz"))

    def get(self, name: str) -> bytes:
        return (self.root / name).read_bytes()

    def put_new(self, name: str, data: bytes) -> bool:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return False
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return True


class GitHubBackend:
    """A private repo as an append-only store. GET to list/read, PUT (create-only) to write. No deletes, no force."""

    def __init__(self, repo: str, token: str, *, branch: str = "main", api: str = "https://api.github.com",
                 transport: httpx.BaseTransport | None = None, timeout: float = 15.0, retries: int = 4,
                 sleep: Callable[[float], None] = time.sleep):
        if not re.fullmatch(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}", repo or ""):
            raise SyncError("OTHMAN_SYNC_REPO must look like owner/name")
        if not token:
            raise SyncError("OTHMAN_SYNC_TOKEN is not set")
        self.repo, self.branch, self.api = repo, branch, api.rstrip("/")
        self.retries, self._sleep = retries, sleep
        self._http = httpx.Client(timeout=timeout, transport=transport, follow_redirects=False, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "othman-sync"})

    def close(self) -> None:
        self._http.close()

    def _req(self, method: str, url: str, **kw) -> httpx.Response:
        try:
            return self._http.request(method, url, **kw)
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise SyncError(f"network error: {type(e).__name__}") from None

    def check(self) -> dict:
        """Refuse to run against a public repository (the knowledge store must stay private)."""
        r = self._req("GET", f"{self.api}/repos/{self.repo}")
        if r.status_code != 200:
            raise SyncError(f"cannot read the sync repository (HTTP {r.status_code})")
        d = r.json()
        if not d.get("private"):
            raise SyncError("the sync repository must be private")
        perms = d.get("permissions") or {}
        if perms and not perms.get("push"):
            raise SyncError("the sync token cannot write to the repository")
        return {"private": True, "default_branch": d.get("default_branch")}

    def list(self) -> list[str]:
        r = self._req("GET", f"{self.api}/repos/{self.repo}/git/trees/{self.branch}", params={"recursive": "1"})
        if r.status_code in (404, 409):          # empty repository or no branch yet
            return []
        if r.status_code != 200:
            raise SyncError(f"listing failed (HTTP {r.status_code})")
        d = r.json()
        if d.get("truncated"):
            log.warning("sync: tree listing truncated by GitHub; some events may be read on a later pull")
        return sorted(t["path"] for t in d.get("tree") or []
                      if t.get("type") == "blob" and str(t.get("path", "")).startswith(EVENT_DIR + "/"))

    def get(self, name: str) -> bytes:
        r = self._req("GET", f"{self.api}/repos/{self.repo}/contents/{name}", params={"ref": self.branch},
                      headers={"Accept": "application/vnd.github.raw"})
        if r.status_code != 200:
            raise SyncError(f"read failed (HTTP {r.status_code})")
        return r.content

    def put_new(self, name: str, data: bytes) -> bool:
        body = {"message": f"othman sync: {name.rsplit('/', 1)[-1]}", "branch": self.branch,
                "content": base64.b64encode(data).decode()}
        for attempt in range(self.retries + 1):
            r = self._req("PUT", f"{self.api}/repos/{self.repo}/contents/{name}", json=body)
            if r.status_code in (200, 201):
                return True
            if r.status_code == 422:             # a file with that name exists: never overwrite it
                return False
            if r.status_code == 404 and attempt == 0:
                # an empty repo has no branch yet; create the first file without a branch
                body.pop("branch", None)
                continue
            if r.status_code in (409, 429, 500, 502, 503) and attempt < self.retries:
                self._sleep(min(8.0, 0.5 * 2 ** attempt))   # another writer moved the branch: retry
                continue
            raise SyncError(f"write failed (HTTP {r.status_code})")
        raise SyncError("write failed after retries")


# ---------------------------------------------------------------- the synced store

def encode_event(ev: dict) -> bytes:
    return gzip.compress(json.dumps(ev, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), mtime=0)


def decode_event(data: bytes) -> dict:
    ev = json.loads(gzip.decompress(data).decode("utf-8"))
    if not isinstance(ev, dict) or ev.get("kind") not in KINDS or not ev.get("key"):
        raise SyncError("bad event")
    return ev


def _version(ev: dict) -> list:
    return [str(ev.get("t", "")), str(ev.get("device", "")), str(ev.get("id", ""))]


class SyncedStore:
    def __init__(self, backend: Backend, *, library: Library | None, notes: Notes | None, state_dir: Path,
                 device: str | None = None, min_interval: float = 15.0, clock: Callable[[], float] = time.monotonic,
                 now: Callable[[], datetime] = _now):
        self.backend, self.library, self.notes = backend, library, notes
        self.state_dir = ensure_dir(Path(state_dir))
        self.outbox = ensure_dir(self.state_dir / "outbox")
        self.state_path = self.state_dir / "state.json"
        self.min_interval, self.clock, self.now = min_interval, clock, now
        self._lock = threading.RLock()
        self._last_pull = -1e18
        self.state = self._load()
        if device:
            self.state["device"] = _slug(device)
        if not self.state.get("device"):
            self.state["device"] = _slug(f"{socket.gethostname()}-{secrets.token_hex(2)}")
        self._save()
        self.last_error: str | None = None

    # ---- state
    def _load(self) -> dict:
        try:
            d = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                d.setdefault("applied", [])
                d.setdefault("versions", {})
                return d
        except (OSError, ValueError):
            pass
        return {"applied": [], "versions": {}, "bootstrapped": False}

    def _save(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, self.state_path)

    @property
    def device(self) -> str:
        return self.state["device"]

    def _newer(self, key: str, ver: list) -> bool:
        cur = self.state["versions"].get(key)
        return cur is None or list(ver) > list(cur)

    # ---- writes (local first, then publish)
    def _publish(self, kind: str, key: str, data: dict) -> dict:
        with self._lock:
            dt = self.now()
            # hybrid clock: an edit made after seeing a version is always newer than it, even if this
            # device's clock runs behind the other one
            cur = self.state["versions"].get(key)
            if cur and str(cur[0]) >= _stamp(dt):
                try:
                    dt = datetime.strptime(str(cur[0]), "%Y%m%dT%H%M%S%fZ").replace(tzinfo=timezone.utc) + timedelta(microseconds=1)
                except ValueError:
                    pass
            ev = {"v": SCHEMA, "id": secrets.token_hex(6), "t": _stamp(dt), "device": self.device,
                  "kind": kind, "key": key, "data": data}
            name = f"{EVENT_DIR}/{ev['t']}-{self.device}-{ev['id']}.json.gz"
            self.state["versions"][key] = _version(ev)
            (self.outbox / name.rsplit("/", 1)[-1]).write_bytes(encode_event(ev))
            self._save()
            self.flush()
            return ev

    def source_put(self, meta: BookMeta) -> dict | None:
        if self.library is None:
            return None
        return self._publish("source.put", f"source:{meta.id}",
                             {"meta": asdict(meta), "chunks": [list(c) for c in self.library.chunks_of(meta.id)]})

    def source_del(self, source_id: str) -> dict:
        return self._publish("source.del", f"source:{source_id}", {})

    def note_put(self, note: Note) -> dict:
        return self._publish("note.put", f"note:{note.id}", note.to_dict())

    def note_del(self, note_id: str) -> dict:
        return self._publish("note.del", f"note:{note_id}", {})

    def flush(self) -> int:
        """Push everything waiting in the outbox. Returns how many were sent."""
        sent = 0
        with self._lock:
            for path in sorted(self.outbox.glob("*.json.gz")):
                name = f"{EVENT_DIR}/{path.name}"
                try:
                    self.backend.put_new(name, path.read_bytes())   # False = already there: also done
                except SyncError as e:
                    self.last_error = _scrub(e)
                    log.warning("sync: push postponed (%s)", self.last_error)
                    break
                except Exception as e:  # never lose the event: it stays in the outbox
                    self.last_error = type(e).__name__
                    log.warning("sync: push postponed (%s)", self.last_error)
                    break
                path.unlink(missing_ok=True)
                if name not in self.state["applied"]:
                    self.state["applied"].append(name)
                sent += 1
            if sent:
                self._save()
        return sent

    # ---- reads
    def pull(self, *, force: bool = False) -> int:
        """Apply remote events not seen yet. Throttled to one listing per min_interval seconds."""
        with self._lock:
            if not force and self.clock() - self._last_pull < self.min_interval:
                return 0
            self._last_pull = self.clock()
            self.flush()
            if not self.state.get("bootstrapped"):
                self.bootstrap()
            try:
                names = self.backend.list()
            except Exception as e:
                self.last_error = _scrub(e)
                log.warning("sync: pull skipped (%s)", self.last_error)
                return 0
            applied = set(self.state["applied"])
            todo = [n for n in names if n not in applied and _NAME.match(n)]
            n_applied = 0
            for name in todo:
                try:
                    ev = decode_event(self.backend.get(name))
                except Exception as e:
                    self.last_error = _scrub(e)
                    log.warning("sync: could not read an event (%s); will retry", self.last_error)
                    continue
                try:
                    self._apply(ev)
                except Exception as e:   # a bad event must not block the rest; it is marked so we don't loop
                    log.warning("sync: skipped an event (%s)", type(e).__name__)
                self.state["applied"].append(name)
                n_applied += 1
            if n_applied:
                if self.notes is not None:
                    self.notes.backfill_cites(self.library)
                self._save()
            self.last_error = None
            return n_applied

    def _apply(self, ev: dict) -> None:
        key, ver, kind, data = ev["key"], _version(ev), ev["kind"], ev.get("data") or {}
        if not self._newer(key, ver):
            return
        rid = key.split(":", 1)[1]
        if kind == "source.put" and self.library is not None:
            m = data.get("meta") or {}
            fields = {k: m.get(k) for k in BookMeta.__dataclass_fields__ if k in m}
            fields["id"] = rid
            meta = BookMeta(**fields)
            chunks = [(str(c[0]), str(c[1])) for c in data.get("chunks") or [] if isinstance(c, (list, tuple)) and len(c) == 2]
            if self.library.get(rid) is None:
                self.library.put_remote(meta, chunks)
        elif kind == "source.del" and self.library is not None:
            if self.library.get(rid) is not None:
                self.library.delete(rid)
        elif kind == "note.put" and self.notes is not None:
            n = {k: data.get(k) for k in ("fact", "topic", "origin", "created_at", "updated_at", "cites")}
            try:
                self.notes.upsert(Note(id=rid, fact=str(n["fact"] or ""), topic=str(n["topic"] or ""),
                                       origin=str(n["origin"] or "claude"), created_at=str(n["created_at"] or ""),
                                       updated_at=str(n["updated_at"] or ""), cites=str(n["cites"] or "")))
            except NoteError:
                return
        elif kind == "note.del" and self.notes is not None:
            self.notes.delete_if_present(rid)
        self.state["versions"][key] = ver

    def bootstrap(self) -> int:
        """First run on a device: publish what it already has, so the other side gets it too."""
        n = 0
        with self._lock:
            self.state["bootstrapped"] = True
            self._save()
            if self.library is not None:
                for b in self.library.list():
                    if f"source:{b.id}" not in self.state["versions"]:
                        self.source_put(b)
                        n += 1
            if self.notes is not None:
                for note in self.notes.list(limit=5000):
                    if f"note:{note.id}" not in self.state["versions"]:
                        self.note_put(note)
                        n += 1
        return n

    def status(self) -> dict:
        return {"enabled": True, "device": self.device, "applied_events": len(self.state["applied"]),
                "pending_push": len(list(self.outbox.glob("*.json.gz"))), "last_error": self.last_error,
                "backend": type(self.backend).__name__}


# ---------------------------------------------------------------- wiring

def build_sync(env=None, *, library: Library | None, notes: Notes | None,
               state_dir: Path | None = None) -> SyncedStore | None:
    """OTHMAN_SYNC unset/off -> None (local only). Any setup problem -> warning + None (local only).

    state_dir must be private to ONE (library, notebook) pair: the state records which events that pair applied."""
    env = os.environ if env is None else env
    mode = str(env.get("OTHMAN_SYNC", "")).strip().lower()
    if mode in ("", "0", "off", "false", "no", "local"):
        return None
    state_dir = Path(env.get("OTHMAN_SYNC_STATE_DIR") or state_dir or (app_data_dir(env) / "sync"))
    interval = float(env.get("OTHMAN_SYNC_INTERVAL") or 15)
    try:
        if mode == "dir":
            root = env.get("OTHMAN_SYNC_DIR")
            if not root:
                raise SyncError("OTHMAN_SYNC_DIR is not set")
            backend: Backend = DirBackend(Path(root).expanduser())
        elif mode == "github":
            backend = GitHubBackend(env.get("OTHMAN_SYNC_REPO", ""), env.get("OTHMAN_SYNC_TOKEN", ""),
                                    branch=env.get("OTHMAN_SYNC_BRANCH") or "main")
            backend.check()
        else:
            raise SyncError(f"unknown OTHMAN_SYNC mode: {mode}")
        store = SyncedStore(backend, library=library, notes=notes, state_dir=state_dir,
                            device=env.get("OTHMAN_SYNC_DEVICE"), min_interval=interval)
        store.pull(force=True)
        log.info("sync on (%s, device %s)", type(backend).__name__, store.device)
        return store
    except Exception as e:
        log.warning("sync disabled, staying local-only: %s", _scrub(e))
        return None


def safe_pull(store: SyncedStore | None) -> None:
    if store is None:
        return
    try:
        store.pull()
    except Exception as e:
        log.warning("sync: pull failed (%s)", type(e).__name__)


def safe_call(store: SyncedStore | None, method: str, *args) -> None:
    if store is None:
        return
    try:
        getattr(store, method)(*args)
    except Exception as e:
        log.warning("sync: %s failed (%s); kept locally", method, type(e).__name__)
