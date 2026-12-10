"""One runner for Othman's autonomous loops (self-learning, daily reflection, radar), per data folder and per fleet.

Two guards, both must say yes before a loop does any work:

1. The host-wide autonomy lock: an exclusive, non-blocking OS file lock on <data>/autonomy.lock. The Telegram bot
   and the A.A.O web app can share one data folder (same container); only the process that holds the lock runs the
   loops, so nothing is ever run twice on the same SQLite files. The lock is released by the OS when the process
   dies (no stale lock files).
2. The leader lease (lease.py) when several hosts run Othman: only the leader learns. Web-only mode
   (OTHMAN_BOT_DISABLED=1) has no lease, so the lock alone decides.

Budgets (shared with learning.py): every model call made by learning, radar and reflection is counted in the same
daily counter (learning.DAILY_CALLS, default 20 a day), so the loops can never spike the free Groq quota.
"""
from __future__ import annotations

import logging
import os
import sys
import threading
from pathlib import Path

log = logging.getLogger(__name__)

LOCK_NAME = "autonomy.lock"
DEFAULT_INTERVAL = 900.0                 # seconds between loop ticks (15 minutes)
MIN_INTERVAL = 120.0


class RunnerLock:
    """Exclusive, non-blocking lock held for the life of the process (or until release())."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._fh = None
        self._mu = threading.Lock()

    @property
    def held(self) -> bool:
        return self._fh is not None

    def try_acquire(self) -> bool:
        with self._mu:
            if self._fh is not None:
                return True
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(self.path, "a+")
            try:
                if sys.platform == "win32":
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                fh.close()
                return False
            try:
                fh.seek(0)
                fh.truncate()
                fh.write(str(os.getpid()))
                fh.flush()
            except OSError:
                pass
            self._fh = fh
            return True

    def release(self) -> None:
        with self._mu:
            fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()


def default_lock(env=None) -> RunnerLock:
    from .paths import app_data_dir
    return RunnerLock(app_data_dir(env) / LOCK_NAME)


def make_gate(lock: RunnerLock | None, lease=None):
    """gate() -> bool for learning.run_loop: the leader lease (if any) AND the host-wide lock."""
    def gate() -> bool:
        if lease is not None and not lease.is_leader():
            return False
        return lock is None or lock.try_acquire()
    return gate


def interval(env=None) -> float:
    env = os.environ if env is None else env
    try:
        v = float(env.get("OTHMAN_AUTONOMY_INTERVAL") or DEFAULT_INTERVAL)
    except ValueError:
        v = DEFAULT_INTERVAL
    return max(MIN_INTERVAL, v)


def start(learner, *, send, gate, extra=(), env=None, name: str = "othman-autonomy") -> threading.Event:
    """Start the one background thread (daemon). Returns its stop event."""
    from . import learning
    stop = threading.Event()
    threading.Thread(target=learning.run_loop, args=(learner,),
                     kwargs={"send": send, "stop": stop, "interval": interval(env), "gate": gate, "extra": tuple(extra)},
                     name=name, daemon=True).start()
    return stop
