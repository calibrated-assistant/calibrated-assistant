"""Who answers Telegram right now: a leader lease shared by every host that runs Othman's bot.

Telegram lets only one program read a bot's updates. Othman can run on two hosts (the Linux box, which sleeps when
idle, and the owner's Windows PC, which is sometimes off). The lease makes sure exactly one of them polls, handles
updates and runs background tasks, and that the other one takes over within about a minute when the leader stops.

How it stays safe
* The lease is one small JSON file on its own branch (`lease`) of the private sync repository. A write is a
  compare-and-swap on the file's blob sha (GitHub rejects a stale sha), so two hosts can never both win.
* The holder renews every `renew` seconds and the lease lasts `ttl` seconds (60 and 20 by default). A host that stops
  (box paused, PC off, crash) simply stops renewing; once the lease has expired the standby takes it.
* A leader is only a leader while the lease is unexpired by the wall clock (checked at every poll and before every
  update is handled), so a host that wakes up from a pause with a stale lease steps down instead of answering.
* The lease also carries the Telegram offset of the last handled update, so a new leader never re-handles what the old
  one already answered; the handler drops anything older than that offset.
* Time comes from GitHub's own `Date` header (host clock skew is measured, not trusted).
* Graceful stop releases the lease at once (expiry 0).
Local-only mode (no sync) has no lease: the bot is simply always its own leader.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import threading
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable

import httpx

log = logging.getLogger(__name__)

LEASE_PATH = "leases/lease.json"
LEASE_BRANCH = "lease"
DEFAULT_TTL = 60.0
DEFAULT_RENEW = 20.0
MARGIN = 8.0          # a leader stops acting this long before its lease runs out


class LeaseError(RuntimeError):
    pass


class _CasLost(LeaseError):
    pass


# ---------------------------------------------------------------- stores (compare-and-swap on one JSON file)

class DirLeaseStore:
    """Tests and `OTHMAN_SYNC=dir`: a file in a shared folder, swapped under a lock."""

    def __init__(self, root: Path | str):
        self.path = Path(root) / "lease.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.skew = 0.0

    def read(self) -> tuple[dict | None, str | None]:
        try:
            raw = self.path.read_bytes()
            return json.loads(raw), hashlib.sha1(raw).hexdigest()
        except (OSError, ValueError):
            return None, None

    def write(self, data: dict, token: str | None) -> str:
        with self._lock:
            cur = self.read()[1]
            if cur != token:
                raise _CasLost("lease changed")
            raw = json.dumps(data, sort_keys=True).encode()
            self.path.write_bytes(raw)
            return hashlib.sha1(raw).hexdigest()


class GitHubLeaseStore:
    """The lease file on its own branch of the private sync repo, via the contents API (sha = the CAS token)."""

    def __init__(self, repo: str, token: str, *, branch: str = LEASE_BRANCH, base_branch: str = "main",
                 api: str = "https://api.github.com", transport: httpx.BaseTransport | None = None):
        self.repo, self.branch, self.base_branch, self.api = repo, branch, base_branch, api.rstrip("/")
        self.skew = 0.0                       # server time minus local time, from the Date header
        self._ready = False
        self._http = httpx.Client(timeout=httpx.Timeout(connect=8.0, read=12.0, write=8.0, pool=8.0), transport=transport,
                                  follow_redirects=False,
                                  headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                           "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "othman-lease"})

    def _req(self, method: str, path: str, **kw) -> httpx.Response:
        try:
            r = self._http.request(method, f"{self.api}/repos/{self.repo}{path}", **kw)
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise LeaseError(f"network error: {type(e).__name__}") from None
        d = r.headers.get("date")
        if d:
            try:
                self.skew = parsedate_to_datetime(d).timestamp() - time.time()
            except (TypeError, ValueError):
                pass
        return r

    def _ensure_branch(self) -> None:
        if self._ready:
            return
        r = self._req("GET", f"/git/ref/heads/{self.branch}")
        if r.status_code == 200:
            self._ready = True
            return
        if r.status_code not in (404, 409):
            raise LeaseError(f"lease branch check failed (HTTP {r.status_code})")
        b = self._req("GET", f"/git/ref/heads/{self.base_branch}")
        if b.status_code != 200:
            raise LeaseError(f"cannot read the base branch (HTTP {b.status_code})")
        sha = (b.json().get("object") or {}).get("sha")
        c = self._req("POST", "/git/refs", json={"ref": f"refs/heads/{self.branch}", "sha": sha})
        if c.status_code not in (200, 201, 422):       # 422: another host created it first
            raise LeaseError(f"cannot create the lease branch (HTTP {c.status_code})")
        self._ready = True

    def read(self) -> tuple[dict | None, str | None]:
        self._ensure_branch()
        r = self._req("GET", f"/contents/{LEASE_PATH}", params={"ref": self.branch})
        if r.status_code == 404:
            return None, None
        if r.status_code != 200:
            raise LeaseError(f"lease read failed (HTTP {r.status_code})")
        j = r.json()
        try:
            return json.loads(base64.b64decode(j["content"])), j["sha"]
        except (KeyError, ValueError):
            return None, j.get("sha")

    def write(self, data: dict, token: str | None) -> str:
        self._ensure_branch()
        body = {"message": f"lease: {data.get('holder')} epoch {data.get('epoch')}", "branch": self.branch,
                "content": base64.b64encode(json.dumps(data, sort_keys=True).encode()).decode()}
        if token:
            body["sha"] = token
        r = self._req("PUT", f"/contents/{LEASE_PATH}", json=body)
        if r.status_code in (200, 201):
            return (r.json().get("content") or {}).get("sha") or ""
        if r.status_code in (409, 422):
            raise _CasLost("lease changed")
        raise LeaseError(f"lease write failed (HTTP {r.status_code})")


# ---------------------------------------------------------------- the lease

class Lease:
    def __init__(self, store, device: str, *, ttl: float = DEFAULT_TTL, renew: float = DEFAULT_RENEW,
                 clock: Callable[[], float] = time.time, owner_id: int | None = None):
        self.store, self.device = store, device
        self.ttl, self.renew, self.clock = float(ttl), float(renew), clock
        self.owner_id = owner_id
        self._leader = False
        self._valid_until = 0.0
        self._holder: str | None = None
        self._epoch = 0
        self._offset = 0
        self._dirty = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._first = threading.Event()
        self._lock = threading.Lock()
        self.on_acquire: Callable[[str | None], None] | None = None   # called with the previous holder
        self.on_lose: Callable[[], None] | None = None
        self.last_error = ""
        self.extra: dict = {}                 # small shared flags (e.g. that the keyboard was announced)

    # -- time: local clock corrected by the measured skew against the server's clock
    def now(self) -> float:
        return self.clock() + float(getattr(self.store, "skew", 0.0) or 0.0)

    # -- what the bot asks
    def is_leader(self) -> bool:
        return self._leader and self.now() < self._valid_until

    @property
    def holder(self) -> str | None:
        return self._holder

    def set_extra(self, key: str, value) -> None:
        with self._lock:
            self.extra[key] = value
        self._dirty.set()

    def shared_offset(self) -> int:
        return self._offset

    def set_offset(self, n: int) -> None:
        """The leader records the offset of the last handled update; the next renewal (right away) publishes it."""
        with self._lock:
            if n > self._offset:
                self._offset = int(n)
        self._dirty.set()

    # -- one round: read, then take / renew / leave alone
    def tick(self) -> bool:
        try:
            data, token = self.store.read()
        except LeaseError as e:
            self._note(e)
            return self.is_leader()      # cannot reach the store: keep leading only until the lease expires on its own
        now = self.now()
        data = data or {}
        holder, expires = data.get("holder"), float(data.get("expires") or 0)
        epoch = int(data.get("epoch") or 0)
        with self._lock:
            self._offset = max(self._offset, int(data.get("offset") or 0))
            offset = self._offset
            for k, v in (data.get("extra") or {}).items():
                self.extra.setdefault(k, v)
            extra = dict(self.extra)
        mine = holder == self.device
        free = (not holder) or expires <= now
        if not (mine or free):
            self._set_follower(holder, epoch)
            return False
        new_epoch = epoch if mine and not free else epoch + 1
        rec = {"holder": self.device, "epoch": new_epoch, "expires": now + self.ttl, "offset": offset,
               "owner_id": self.owner_id or data.get("owner_id"), "extra": extra, "renewed": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))}
        try:
            self.store.write(rec, token)
        except _CasLost:
            self._set_follower(None, epoch)      # someone else won this round
            return False
        except LeaseError as e:
            self._note(e)
            return self.is_leader()
        was = self._leader and self.now() < self._valid_until
        self._valid_until = now + self.ttl - MARGIN
        self._epoch, self._holder, self._leader = new_epoch, self.device, True
        self.last_error = ""
        if not was:
            log.info("lease: %s is now the leader (epoch %d, previous holder %s)", self.device, new_epoch, holder or "none")
            if self.on_acquire:
                try:
                    self.on_acquire(holder if holder != self.device else None)
                except Exception as e:      # never let a hook kill the lease thread
                    log.warning("lease on_acquire failed: %s", type(e).__name__)
        return True

    def _set_follower(self, holder, epoch) -> None:
        if self._leader:
            log.info("lease: %s stepped down (holder now %s)", self.device, holder or "someone else")
            if self.on_lose:
                try:
                    self.on_lose()
                except Exception:
                    pass
        elif holder != self._holder and holder:
            log.info("lease: standby, %s is the leader", holder)
        self._leader, self._holder, self._epoch = False, holder, epoch

    def _note(self, e: Exception) -> None:
        msg = str(e)
        if msg != self.last_error:
            log.warning("lease: %s", msg)
        self.last_error = msg

    def release(self) -> None:
        """Graceful stop: hand the lease over at once."""
        if not self._leader:
            return
        try:
            data, token = self.store.read()
            if data and data.get("holder") == self.device:
                data = {**data, "expires": 0, "offset": max(self._offset, int(data.get("offset") or 0))}
                self.store.write(data, token)
                log.info("lease: released")
        except Exception as e:
            log.warning("lease release failed (%s)", type(e).__name__)
        self._leader = False

    # -- thread
    def start(self, wait: float = 12.0) -> None:
        def run():
            while not self._stop.is_set():
                try:
                    self.tick()
                except Exception as e:
                    self._note(e)
                self._first.set()
                self._dirty.wait(self.renew)
                self._dirty.clear()
        self._thread = threading.Thread(target=run, name="othman-lease", daemon=True)
        self._thread.start()
        self._first.wait(wait)

    def stop(self) -> None:
        self._stop.set()
        self._dirty.set()
        self.release()
