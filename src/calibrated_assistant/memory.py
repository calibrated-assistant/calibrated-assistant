"""MODULE 3 - LONG-TERM MEMORY (the "hippocampus").

A local SQLite file that remembers every question the assistant has answered and, once the
truth is known, how it turned out. From those *outcomes* it learns how trustworthy its own
confidence is, per category - this is how it "learns from calibration mistakes".

Honest design notes:
  * It learns a CALIBRATION FACTOR per category (how much to shrink its confidence), not
    the answers. Memorising the answer key of a fixed public practice set would be cheating
    and would make the score meaningless, so exact-statement recall is OFF unless you opt in.
  * The factor uses a "rule of succession" estimate (hits+1)/(n+2), so a lucky 10/10 does not
    make it cocky.
  * Everything is local; nothing here is sent anywhere.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS episodes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL, source TEXT NOT NULL, qid TEXT, statement TEXT NOT NULL, category TEXT NOT NULL,
  answer TEXT NOT NULL, confidence REAL NOT NULL, p_true REAL NOT NULL,
  truth INTEGER, brier REAL, hit INTEGER, method TEXT
);
CREATE INDEX IF NOT EXISTS idx_ep_cat ON episodes(category);
"""


@dataclass
class CategoryStats:
    category: str
    n: int            # resolved, non-abstained episodes
    hits: int
    mean_confidence: float
    mean_brier: float  # over resolved episodes incl. abstentions

    @property
    def hit_rate(self) -> float:
        return self.hits / self.n if self.n else 0.0


@dataclass
class Calibration:
    factor: float     # multiply (confidence - 0.5) by this; 1.0 = no change
    basis: str        # human-readable explanation, saved in the trace


class Memory:
    def __init__(self, path: str | Path = ":memory:"):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = str(path)
        # check_same_thread=False: the local web UI serves requests on a thread pool.
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _run(self, sql: str, args: tuple = (), *, fetch: str | None = None, script: str | None = None):
        with self._lock:
            if script:
                self._db.executescript(script)
                return None
            cur = self._db.execute(sql, args)
            if fetch == "one":
                return cur.fetchone()
            if fetch == "all":
                return cur.fetchall()
            self._db.commit()
            return None

    def record(self, *, source: str, statement: str, category: str, answer: str, confidence: float,
               p_true: float, truth: bool | None, qid: str | None = None, method: str = "") -> None:
        hit = None if (truth is None or answer == "idk") else int((answer == "yes") == truth)
        brier = None if truth is None else (p_true - float(truth)) ** 2
        self._run(
            "INSERT INTO episodes(ts,source,qid,statement,category,answer,confidence,p_true,truth,brier,hit,method)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (time.strftime("%Y-%m-%dT%H:%M:%S%z"), source, qid, statement, category, answer, confidence,
             p_true, None if truth is None else int(truth), brier, hit, method))

    def stats(self, category: str | None = None, model_only: bool = True) -> CategoryStats:
        """Outcome statistics. By default only answers that were *estimated* (the model's, or a public-data
        forecast's): answers proved by a tool are always right and would make the assistant look better
        calibrated than it is."""
        where = "WHERE truth IS NOT NULL" + (" AND category=?" if category else "") + (" AND method IN ('model','data')" if model_only else "")
        args = (category,) if category else ()
        row = self._run(
            f"SELECT COUNT(CASE WHEN hit IS NOT NULL THEN 1 END) n, COALESCE(SUM(hit),0) hits,"
            f" COALESCE(AVG(CASE WHEN hit IS NOT NULL THEN confidence END),0) mc, COALESCE(AVG(brier),0) mb"
            f" FROM episodes {where}", args, fetch="one")
        return CategoryStats(category or "ALL", row["n"], row["hits"], row["mc"], row["mb"])

    def all_category_stats(self) -> list[CategoryStats]:
        cats = [r[0] for r in self._run("SELECT DISTINCT category FROM episodes WHERE truth IS NOT NULL AND method IN ('model','data') ORDER BY 1", fetch="all")]
        return [self.stats(c) for c in cats]

    def calibration_for(self, category: str, min_n: int = 5, floor: float = 0.2) -> Calibration:
        """How much should confidence in this category be shrunk toward 0.5, based on past outcomes?"""
        st, basis = self.stats(category), f"category {category}"
        if st.n < min_n:
            st, basis = self.stats(None), "all categories (too little data in this one)"
            if st.n < min_n:
                return Calibration(1.0, f"no calibration: only {st.n} resolved answers (need {min_n})")
        smoothed_hit = (st.hits + 1) / (st.n + 2)
        spread = st.mean_confidence - 0.5
        if spread <= 0 or smoothed_hit >= st.mean_confidence:
            return Calibration(1.0, f"{basis}: not overconfident (conf {st.mean_confidence:.2f} vs hit {smoothed_hit:.2f}, n={st.n})")
        factor = max(floor, (smoothed_hit - 0.5) / spread)
        return Calibration(factor, f"{basis}: conf {st.mean_confidence:.2f} vs smoothed hit rate {smoothed_hit:.2f} (n={st.n}) -> shrink x{factor:.2f}")

    def recall_exact(self, statement: str):
        """Opt-in only (see module docstring). Returns the latest resolved episode for this exact text."""
        return self._run("SELECT * FROM episodes WHERE statement=? AND truth IS NOT NULL ORDER BY id DESC LIMIT 1",
                         (statement,), fetch="one")

    def episodes(self, limit: int = 200, category: str | None = None) -> list[dict]:
        """Recent episodes, newest first. Used by the local UI."""
        q = ("SELECT id, ts, source, qid, statement, category, answer, confidence, p_true,"
             " truth, brier, hit, method FROM episodes")
        args: tuple = ()
        if category:
            q += " WHERE category=?"
            args = (category,)
        q += " ORDER BY id DESC LIMIT ?"
        args = args + (int(limit),)
        rows = self._run(q, args, fetch="all")
        out = []
        for r in rows:
            d = dict(r)
            if d.get("truth") is not None:
                d["truth"] = bool(d["truth"])
            if d.get("hit") is not None:
                d["hit"] = bool(d["hit"])
            out.append(d)
        return out
