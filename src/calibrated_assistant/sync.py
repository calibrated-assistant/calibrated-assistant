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
KINDS = ("source.put", "source.del", "note.put", "note.del", "task.put")
_NAME = re.compile(r"^events/\d{8}T\d{6}\d{6}Z-[a-z0-9-]{1,40}-[0-9a-f]{12}\.json\.gz$")
_TOKEN_SHAPE = re.compile(r"(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")


class SyncError(RuntimeError):
    pass


class _Retry(SyncError):
    """The tip moved; the caller should reload the tree and try the batch again."""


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
    def put_many(self, items: list[tuple[str, bytes]]) -> list[str]: ...  # names that are now on the store
    def get_many(self, names: list[str]) -> dict[str, bytes]: ...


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

    def put_many(self, items: list[tuple[str, bytes]]) -> list[str]:
        done = []
        for name, data in items:
            self.put_new(name, data)   # False = already there: also done
            done.append(name)
        return done

    def get_many(self, names: list[str]) -> dict[str, bytes]:
        out = {}
        for n in names:
            path = self.root / n
            if path.is_file():
                out[n] = path.read_bytes()
        return out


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
        self._tree: dict[str, dict] | None = None   # path -> {sha, size?} from the last listing
        self._blobs: dict[str, bytes] = {}          # sha -> content, filled by get_many
        self._http = httpx.Client(timeout=httpx.Timeout(connect=min(10.0, float(timeout)), read=float(timeout),
                                                      write=min(10.0, float(timeout)), pool=10.0),
                            transport=transport, follow_redirects=False, headers={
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

    def _load_tree(self) -> dict[str, dict]:
        r = self._req("GET", f"{self.api}/repos/{self.repo}/git/trees/{self.branch}", params={"recursive": "1"})
        if r.status_code in (404, 409):          # empty repository or no branch yet
            self._tree = {}
            return self._tree
        if r.status_code != 200:
            raise SyncError(f"listing failed (HTTP {r.status_code})")
        d = r.json()
        if d.get("truncated"):
            log.warning("sync: tree listing truncated by GitHub; some events may be read on a later pull")
        self._tree = {t["path"]: t for t in d.get("tree") or [] if t.get("type") == "blob"}
        return self._tree

    def list(self) -> list[str]:
        tree = self._load_tree()
        return sorted(p for p in tree if p.startswith(EVENT_DIR + "/"))

    def get(self, name: str) -> bytes:
        got = self.get_many([name])
        if name not in got:
            raise SyncError(f"read failed (missing {name})")
        return got[name]

    def get_many(self, names: list[str]) -> dict[str, bytes]:
        """Fetch many event files. Uses the cached tree's blob SHAs so each file is one blob GET, not a contents GET."""
        if not names:
            return {}
        tree = self._tree if self._tree is not None else self._load_tree()
        out: dict[str, bytes] = {}
        for name in names:
            info = tree.get(name)
            sha = (info or {}).get("sha")
            if sha and sha in self._blobs:
                out[name] = self._blobs[sha]
                continue
            if sha:
                r = self._req("GET", f"{self.api}/repos/{self.repo}/git/blobs/{sha}",
                              headers={"Accept": "application/vnd.github.raw"})
                if r.status_code == 200:
                    self._blobs[sha] = r.content
                    out[name] = r.content
                    continue
            # fallback: contents API (raw). Used when the tree has no sha for this path.
            r = self._req("GET", f"{self.api}/repos/{self.repo}/contents/{name}", params={"ref": self.branch},
                          headers={"Accept": "application/vnd.github.raw"})
            if r.status_code == 200:
                out[name] = r.content
        return out

    def put_new(self, name: str, data: bytes) -> bool:
        """True if this call created the file; False if the name was already on the store."""
        try:
            present = set((self._tree if self._tree is not None else self._load_tree()).keys())
        except SyncError:
            present = set()
        if name in present:
            return False
        return name in self.put_many([(name, data)])

    def put_many(self, items: list[tuple[str, bytes]]) -> list[str]:
        """One git commit for the whole batch. Existing paths are left alone (create-only). Empty input -> []."""
        if not items:
            return []
        # drop names already on the tip so a restart never rewrites an event
        try:
            present = set((self._tree if self._tree is not None else self._load_tree()).keys())
        except SyncError:
            present = set()
        fresh = [(n, d) for n, d in items if n not in present]
        already = [n for n, _ in items if n in present]
        if not fresh:
            return already
        last_err = "write failed"
        for attempt in range(self.retries + 1):
            try:
                self._commit_batch(fresh)
                self._tree = None   # tip moved
                self._blobs.clear()
                return already + [n for n, _ in fresh]
            except _Retry as e:
                last_err = str(e)
                if attempt >= self.retries:
                    break
                self._sleep(min(8.0, 0.5 * 2 ** attempt))
                self._tree = None
                continue
        raise SyncError(last_err)

    def _head(self) -> tuple[str | None, str | None]:
        """(commit sha, tree sha) of the branch, or (None, None) if the branch does not exist yet."""
        r = self._req("GET", f"{self.api}/repos/{self.repo}/git/ref/heads/{self.branch}")
        if r.status_code in (404, 409):
            return None, None
        if r.status_code != 200:
            raise SyncError(f"read ref failed (HTTP {r.status_code})")
        sha = (r.json().get("object") or {}).get("sha")
        if not sha:
            return None, None
        c = self._req("GET", f"{self.api}/repos/{self.repo}/git/commits/{sha}")
        if c.status_code != 200:
            raise SyncError(f"read commit failed (HTTP {c.status_code})")
        tree = c.json().get("tree")
        tree_sha = tree.get("sha") if isinstance(tree, dict) else tree
        return sha, tree_sha

    def _commit_batch(self, items: list[tuple[str, bytes]]) -> None:
        parent, base_tree = self._head()
        entries = []
        for name, data in items:
            r = self._req("POST", f"{self.api}/repos/{self.repo}/git/blobs",
                          json={"content": base64.b64encode(data).decode(), "encoding": "base64"})
            if r.status_code not in (200, 201):
                if r.status_code in (409, 422, 429, 500, 502, 503):
                    raise _Retry(f"blob failed (HTTP {r.status_code})")
                raise SyncError(f"blob failed (HTTP {r.status_code})")
            entries.append({"path": name, "mode": "100644", "type": "blob", "sha": r.json()["sha"]})
        tree_body: dict = {"tree": entries}
        if base_tree:
            tree_body["base_tree"] = base_tree
        r = self._req("POST", f"{self.api}/repos/{self.repo}/git/trees", json=tree_body)
        if r.status_code not in (200, 201):
            if r.status_code in (409, 422, 429, 500, 502, 503):
                raise _Retry(f"tree failed (HTTP {r.status_code})")
            raise SyncError(f"tree failed (HTTP {r.status_code})")
        tree_sha = r.json()["sha"]
        n = len(items)
        message = f"othman sync: {n} event{'s' if n != 1 else ''}"
        commit_body: dict = {"message": message, "tree": tree_sha, "parents": [parent] if parent else []}
        r = self._req("POST", f"{self.api}/repos/{self.repo}/git/commits", json=commit_body)
        if r.status_code not in (200, 201):
            if r.status_code in (409, 422, 429, 500, 502, 503):
                raise _Retry(f"commit failed (HTTP {r.status_code})")
            raise SyncError(f"commit failed (HTTP {r.status_code})")
        new_sha = r.json()["sha"]
        if parent:
            r = self._req("PATCH", f"{self.api}/repos/{self.repo}/git/refs/heads/{self.branch}",
                          json={"sha": new_sha, "force": False})
            if r.status_code in (200, 201):
                return
            if r.status_code in (409, 422):      # non-fast-forward: another writer moved the tip
                raise _Retry(f"ref update not fast-forward (HTTP {r.status_code})")
            if r.status_code in (429, 500, 502, 503):
                raise _Retry(f"ref update failed (HTTP {r.status_code})")
            raise SyncError(f"ref update failed (HTTP {r.status_code})")
        # first commit on an empty repo: create the branch
        r = self._req("POST", f"{self.api}/repos/{self.repo}/git/refs",
                      json={"ref": f"refs/heads/{self.branch}", "sha": new_sha})
        if r.status_code in (200, 201):
            return
        if r.status_code in (409, 422):          # someone else created the branch first
            raise _Retry(f"ref create not fast-forward (HTTP {r.status_code})")
        raise SyncError(f"ref create failed (HTTP {r.status_code})")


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
                 now: Callable[[], datetime] = _now, tasks=None):
        self.backend, self.library, self.notes = backend, library, notes
        self.tasks = tasks   # optional TaskStore: tasks created in Claude run on the box worker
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
        self._bg: threading.Thread | None = None
        self._started = False

    def start(self, *, check=None) -> None:
        """Kick the first pull (and an optional backend.check) in a background thread.

        MCP initialize and tools/list must not wait on this. Later pull()/flush() join the
        in-flight start briefly; they never run a second bootstrap in parallel.
        """
        with self._lock:
            if self._started:
                return
            self._started = True

        def run():
            try:
                if callable(check):
                    check()
                self.pull(force=True)
            except Exception as e:
                self.last_error = _scrub(e)
                log.warning("sync: first pull failed (%s); will retry on the next read", self.last_error)

        self._bg = threading.Thread(target=run, name="othman-sync", daemon=True)
        self._bg.start()

    def _join_start(self, timeout: float = 1.5) -> None:
        t = self._bg
        if t is not None and t.is_alive():
            t.join(timeout=timeout)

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
    def _publish(self, kind: str, key: str, data: dict, *, flush: bool = True) -> dict:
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
            if flush:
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

    def task_put(self, task) -> dict | None:
        if self.tasks is None:
            return None
        return self._publish("task.put", f"task:{task.id}", task.to_dict())

    def flush(self) -> int:
        """Push everything waiting in the outbox in one batch. Returns how many were sent.

        A name that is already on the remote is treated as done (a restart never duplicates an event).
        A failed batch leaves every remaining file in the outbox.
        """
        with self._lock:
            paths = sorted(self.outbox.glob("*.json.gz"))
            if not paths:
                return 0
            items = [(f"{EVENT_DIR}/{p.name}", p.read_bytes()) for p in paths]
            by_name = {n: p for n, p in zip((n for n, _ in items), paths)}
            try:
                if hasattr(self.backend, "put_many"):
                    done = list(self.backend.put_many(items))
                else:
                    done = []
                    for name, data in items:
                        self.backend.put_new(name, data)
                        done.append(name)
            except SyncError as e:
                self.last_error = _scrub(e)
                log.warning("sync: push postponed (%s)", self.last_error)
                return 0
            except Exception as e:  # never lose the event: it stays in the outbox
                self.last_error = type(e).__name__
                log.warning("sync: push postponed (%s)", self.last_error)
                return 0
            sent = 0
            for name in done:
                path = by_name.get(name)
                if path is not None:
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
        if threading.current_thread() is not self._bg:
            self._join_start(1.5 if force else 0.2)
            if self._bg is not None and self._bg.is_alive():
                return 0          # first pull still running; answer from the local copy
        with self._lock:
            if not force and self.clock() - self._last_pull < self.min_interval:
                return 0
            self._last_pull = self.clock()
            if not self.state.get("bootstrapped"):
                self.bootstrap()
            self.flush()
            try:
                names = self.backend.list()
            except Exception as e:
                self.last_error = _scrub(e)
                log.warning("sync: pull skipped (%s)", self.last_error)
                return 0
            applied = set(self.state["applied"])
            todo = [n for n in names if n not in applied and _NAME.match(n)]
            n_applied = 0
            blobs: dict[str, bytes] = {}
            if todo:
                try:
                    if hasattr(self.backend, "get_many"):
                        blobs = self.backend.get_many(todo)
                    else:
                        blobs = {n: self.backend.get(n) for n in todo}
                except Exception as e:
                    self.last_error = _scrub(e)
                    log.warning("sync: pull skipped (%s)", self.last_error)
                    return 0
            for name in todo:
                raw = blobs.get(name)
                if raw is None:
                    try:
                        raw = self.backend.get(name)
                    except Exception as e:
                        self.last_error = _scrub(e)
                        log.warning("sync: could not read an event (%s); will retry", self.last_error)
                        continue
                try:
                    ev = decode_event(raw)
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
        if kind == "task.put":
            # tasks merge field by field (executor rev, sticky cancel), whatever order events arrive in
            if self.tasks is not None:
                self.tasks.merge_remote(data)
            if self._newer(key, ver):
                self.state["versions"][key] = ver
            return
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
                        self._publish("source.put", f"source:{b.id}",
                                      {"meta": asdict(b), "chunks": [list(c) for c in self.library.chunks_of(b.id)]},
                                      flush=False)
                        n += 1
            if self.notes is not None:
                for note in self.notes.list(limit=5000):
                    if f"note:{note.id}" not in self.state["versions"]:
                        self._publish("note.put", f"note:{note.id}", note.to_dict(), flush=False)
                        n += 1
            if self.tasks is not None:
                for t in self.tasks.list(limit=500):
                    if f"task:{t.id}" not in self.state["versions"]:
                        self._publish("task.put", f"task:{t.id}", t.to_dict(), flush=False)
                        n += 1
        return n

    def status(self) -> dict:
        starting = bool(self._bg is not None and self._bg.is_alive())
        return {"enabled": True, "device": self.device, "applied_events": len(self.state["applied"]),
                "pending_push": len(list(self.outbox.glob("*.json.gz"))), "last_error": self.last_error,
                "backend": type(self.backend).__name__, "starting": starting}


# ---------------------------------------------------------------- wiring

def build_sync(env=None, *, library: Library | None, notes: Notes | None,
               state_dir: Path | None = None, tasks=None) -> SyncedStore | None:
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
            # check() and the first pull run in the background so MCP initialize is not blocked
        else:
            raise SyncError(f"unknown OTHMAN_SYNC mode: {mode}")
        store = SyncedStore(backend, library=library, notes=notes, state_dir=state_dir,
                            device=env.get("OTHMAN_SYNC_DEVICE"), min_interval=interval, tasks=tasks)
        store.start(check=getattr(backend, "check", None))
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
