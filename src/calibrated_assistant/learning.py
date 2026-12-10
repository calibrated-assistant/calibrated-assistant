"""Othman's self-learning rule (owner's spec, 9 Dec 2026): he learns from his own mistakes, and nothing counts as
«learned» without evidence from a test.

1. Gaps (learning_gaps, local SQLite) come from four places only:
     * idk         - every «ما بعرف» answer;
     * academy     - every failed academy task (read from the evidence ledger);
     * correction  - every correction from the owner (/correct, or a reply to Othman's message that reads like one);
     * mizan       - resolved Mizan questions he answered wrongly, read from his OWN calibration memory (filled by the
                     existing read-only path); nothing is sent to Mizan and the Mizan client is never imported here.
2. Learning reads only the local library and saved notes (the owner's sources) and writes a short summary with the
   source ids. Sites mentioned by the model that are not allowed become SUGGESTIONS for the owner, never additions.
3. Each lesson becomes a skill tagged with its gap. It is never used in answers until it is TESTED (skills.context_for
   shows TESTED skills only), and wherever it is listed its status is shown.
4. Testing is a practice task from the bank (outside the repo, generated on the host). Othman never writes his own
   tests and never sees expected values. Pass = TESTED; fail = FAILED with his diagnosis and fix, at most 3 attempts,
   then the gap waits for the next day.
5. Every practice attempt is a task_attempt record in the chained ledger; calibration (Brier of p_pass) comes from them.
6. A weekly report to the owner: new gaps, skills that became TESTED or FAILED, and whether calibration improved.
7. Limits: no change to his own code, settings or site list; the routine model only (no paid model); nothing sent to
   Mizan; at most DAILY_GAPS gaps and DAILY_CALLS model calls a day; /learning off stops it at once.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import skills as sk

log = logging.getLogger(__name__)

DAILY_GAPS = 3
DAILY_CALLS = 20
MAX_ATTEMPTS = 3
SOURCES = ("idk", "academy", "correction", "mizan", "radar")   # radar: a preprint that contradicts a TESTED skill
STATUSES = ("open", "learned", "needs_task", "no_source", "tested", "failed", "waiting")
# A correction must OPEN with a clear marker (first words), must not be a question, and must be short: ordinary
# chat that merely contains «الصح» or «actually» somewhere is not a correction (review finding T-27).
_CORRECTION_START = re.compile(
    r"^\s*(?:لا\s*[،,]?\s*)?(?:غلط|غلطان|خطأ|خطا|مش صح|مو صح|مش مزبوط|مش هيك|هاد غلط|هذا خطأ|"
    r"تصحيح\s*[:：]|الصح(?:يح)?\s+(?:إنه|انه|إن|ان|هو|هي)|صحّح|wrong|incorrect|that'?s (?:wrong|not right|incorrect)|"
    r"not right|correction\s*:)(?=$|[\s،,.!:：])", re.I)
_QUESTION = re.compile(r"[?؟]\s*$|^\s*(?:هل|شو|ليش|كيف|وين|مين|قديش|ايمتى|إيمتى|what|why|how|when|where|who|is|are|can|could|do|does)\b",
                       re.I)
CORRECTION_MAX_CHARS = 400


class LearningError(RuntimeError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(d: datetime) -> str:
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def _day(d: datetime | None = None) -> str:
    from .tasks import local_tz
    return (d or _now()).astimezone(local_tz()).strftime("%Y-%m-%d")


def looks_like_correction(text: str) -> bool:
    """Strict: a short, non-question message that STARTS with a correction marker («غلط، ...», «wrong: ...»).
    /correct stays the explicit way; this only catches a clear reply to Othman's own message."""
    s = " ".join(str(text or "").split())
    if not (3 <= len(s) <= CORRECTION_MAX_CHARS) or s.startswith("/"):
        return False
    if _QUESTION.search(s):
        return False
    return bool(_CORRECTION_START.search(s))


def unsafe_code(code: str) -> str:
    """The first unsafe construct in code Othman wrote while learning ("" when none). The check lives in sandbox.py:
    such code is never sent to the sandbox at all (defence in depth; the sandbox blocks it at run time too)."""
    from . import sandbox
    return sandbox.static_check(code)


@dataclass
class Gap:
    id: int
    source: str
    text: str
    detail: dict = field(default_factory=dict)
    status: str = "open"
    skill: str = ""
    task: str = ""
    attempts: int = 0
    next_try: str = ""
    created_at: str = ""
    updated_at: str = ""


class GapStore:
    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(
                "CREATE TABLE IF NOT EXISTS learning_gaps (id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT UNIQUE, "
                "source TEXT NOT NULL, text TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL, "
                "skill TEXT NOT NULL DEFAULT '', task TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0, "
                "next_try TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS learning_counters (day TEXT, name TEXT, n INTEGER, PRIMARY KEY (day, name));"
                "CREATE TABLE IF NOT EXISTS learning_suggestions (host TEXT PRIMARY KEY, reason TEXT, gap INTEGER, "
                "created_at TEXT, status TEXT NOT NULL DEFAULT 'pending');")
            self._db.commit()

    def _row(self, r) -> Gap:
        d = dict(r)
        d.pop("key", None)
        d["detail"] = json.loads(d.get("detail") or "{}")
        return Gap(**d)

    def add(self, source: str, text: str, detail: dict | None = None) -> Gap | None:
        """A new gap, or None when the same one is already recorded (one gap per source + text)."""
        if source not in SOURCES:
            raise LearningError(f"unknown gap source {source!r}")
        text = " ".join(str(text or "").split())[:600]
        if len(text) < 3:
            return None
        from . import policy
        if policy.secret_kind(text):
            return None                                    # never store a secret, not even as a gap
        key = hashlib.sha256(f"{source}|{text.casefold()}".encode()).hexdigest()
        now = _iso(_now())
        with self._lock:
            try:
                cur = self._db.execute(
                    "INSERT INTO learning_gaps(key, source, text, detail, status, created_at, updated_at) "
                    "VALUES(?,?,?,?,?,?,?)", (key, source, text, json.dumps(detail or {}, ensure_ascii=False),
                                              "open", now, now))
                self._db.commit()
            except sqlite3.IntegrityError:
                return None
        return self.get(cur.lastrowid)

    def get(self, gid: int) -> Gap | None:
        with self._lock:
            r = self._db.execute("SELECT * FROM learning_gaps WHERE id=?", (int(gid),)).fetchone()
        return self._row(r) if r else None

    def list(self, *, status: str | None = None, since: str = "", limit: int = 200) -> list[Gap]:
        q, args = "SELECT * FROM learning_gaps WHERE 1=1", []
        if status:
            q += " AND status=?"
            args.append(status)
        if since:
            q += " AND created_at>=?"
            args.append(since)
        with self._lock:
            rows = self._db.execute(q + " ORDER BY id LIMIT ?", (*args, int(limit))).fetchall()
        return [self._row(r) for r in rows]

    def save(self, g: Gap) -> None:
        g.updated_at = _iso(_now())
        with self._lock:
            self._db.execute("UPDATE learning_gaps SET status=?, skill=?, task=?, attempts=?, next_try=?, detail=?, "
                             "updated_at=? WHERE id=?", (g.status, g.skill, g.task, g.attempts, g.next_try,
                                                         json.dumps(g.detail, ensure_ascii=False), g.updated_at, g.id))
            self._db.commit()

    def count(self, name: str, day: str | None = None) -> int:
        with self._lock:
            r = self._db.execute("SELECT n FROM learning_counters WHERE day=? AND name=?", (day or _day(), name)).fetchone()
        return int(r["n"]) if r else 0

    def bump(self, name: str, n: int = 1) -> int:
        day = _day()
        with self._lock:
            self._db.execute("INSERT INTO learning_counters(day, name, n) VALUES(?,?,?) ON CONFLICT(day, name) "
                             "DO UPDATE SET n = n + ?", (day, name, n, n))
            self._db.commit()
        return self.count(name, day)

    def suggest_host(self, host: str, reason: str, gap: int) -> bool:
        with self._lock:
            try:
                self._db.execute("INSERT INTO learning_suggestions(host, reason, gap, created_at) VALUES(?,?,?,?)",
                                 (host, reason[:300], gap, _iso(_now())))
                self._db.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def suggestions(self, status: str = "pending") -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM learning_suggestions WHERE status=?", (status,)).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------- on / off (owner only, takes effect at once)

class Switch:
    """/learning on|off. Stored in a small file; read before every step, so «off» stops the next step at once."""

    def __init__(self, path: Path | str):
        self.path = Path(path)

    def on(self) -> bool:
        try:
            return json.loads(self.path.read_text(encoding="utf-8")).get("on") is True
        except (OSError, ValueError):
            return False                                    # off until the owner turns it on

    def set(self, on: bool) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"on": bool(on), "at": _iso(_now())}), encoding="utf-8")


# ---------------------------------------------------------------- the learner

_LEARN_SYSTEM = (
    "You are Othman. You failed or were corrected on the GAP below. Learn ONLY from the numbered SOURCES given (the "
    "owner's own library and notes). Answer ONLY with JSON: {\"summary_ar\": \"<= 3 short lines in Palestinian "
    "Arabic\", \"lesson\": \"one actionable lesson in English\", \"code\": \"optional small Python sketch of the "
    "lesson, or empty\", \"used\": [source numbers you used], \"other_sites\": [domains you would read next, if any]}. "
    "If the sources do not cover the gap, set used to [] and say so in summary_ar. Never invent a source.")

_WORD = re.compile(r"[a-z0-9؀-ۿ]{3,}")
_STOP = {"the", "and", "for", "with", "that", "this", "from", "into", "are", "was", "what", "how", "why", "when",
         "will", "can", "you", "your", "his", "her", "not", "but", "all", "any", "one", "two", "هل", "شو", "على", "في",
         "من", "عن", "مع", "اللي", "هاد", "هاي", "كان", "رح", "بدي"}


def _tokens(text: str) -> set:
    return {w for w in _WORD.findall((text or "").lower()) if w not in _STOP}


class Learner:
    def __init__(self, gaps: GapStore, switch: Switch, *, academy, skills: sk.SkillStore, model=None,
                 library=None, notes=None, memory=None, send=None, clock=_now,
                 daily_gaps: int = DAILY_GAPS, daily_calls: int = DAILY_CALLS, require_sandbox: bool = True):
        self.gaps, self.switch, self.academy, self.skills = gaps, switch, academy, skills
        self.model, self.library, self.notes, self.memory = model, library, notes, memory
        self.send, self.clock = send, clock
        self.daily_gaps, self.daily_calls = daily_gaps, daily_calls
        self.require_sandbox = require_sandbox            # tests may inject a fake runner; production never does

    def sandbox_ok(self) -> bool:
        """Practice code runs ONLY through Othman's isolated sandbox runner (never a bare exec or child process)."""
        from . import sandbox
        runner = getattr(self.academy, "runner", None)
        if runner is None:
            return False
        return sandbox.is_sandbox_runner(runner) or not self.require_sandbox

    # ------------------------------------------------ the four gap sources
    def note_idk(self, statement: str, why: str = "") -> Gap | None:
        return self.gaps.add("idk", statement, {"why": why})

    def note_correction(self, original: str, correction: str) -> Gap | None:
        return self.gaps.add("correction", correction, {"original": (original or "")[:600]})

    def collect_academy(self) -> int:
        """Failed academy tasks from the ledger: task id and topic only, never hidden tests."""
        n = 0
        for ex in self.academy.ledger.records("exam_attempt"):
            for t in ex["evidence"].get("tasks", []):
                if not t.get("passed"):
                    n += self.gaps.add("academy", f"{t['task']} ({t.get('topic', '')})",
                                       {"task": t["task"], "topic": t.get("topic", ""), "exam": ex["id"]}) is not None
        return n

    def collect_mizan(self) -> int:
        """Resolved questions he answered wrongly, from his own calibration memory (read-only)."""
        if self.memory is None:
            return 0
        n = 0
        for e in self.memory.episodes(limit=500):
            truth, ans = e.get("truth"), str(e.get("answer") or "").lower()
            if truth is None or ans not in ("yes", "no"):
                continue
            if (ans == "yes") != bool(truth):
                n += self.gaps.add("mizan", e["statement"], {"qid": e.get("qid"), "answered": ans,
                                                             "truth": bool(truth)}) is not None
        return n

    # ------------------------------------------------ budget and switch
    def _call_ok(self) -> bool:
        return self.gaps.count("calls") < self.daily_calls

    def _model(self):
        from .roles import unwrap
        return unwrap(self.model)                         # the routine model: never the strong / paid route

    def _counted_solver(self):
        from .academy import model_solver
        inner = model_solver(self._model())
        self._halted = ""

        def solve(task, history):
            if not self.switch.on():
                self._halted = "learning was switched off"
            elif not self._call_ok():
                self._halted = "daily model-call limit reached"
            if self._halted:
                raise LearningError(self._halted)        # the sandbox loop sees a crash; we report a stop
            self.gaps.bump("calls")
            out = inner(task, history)
            bad = unsafe_code(str((out or {}).get("code") or "")) if isinstance(out, dict) else ""
            if bad:
                # never sent to the sandbox: the attempt is recorded as a failure with the reason
                out = dict(out, code="", diagnosis=f"blocked before the sandbox: unsafe construct «{bad}»",
                           fix="solve it with plain computation only (no processes, network, files or eval)")
            return out
        return solve

    # ------------------------------------------------ one step
    def due(self) -> Gap | None:
        now = _iso(self.clock())
        for status in ("waiting", "learned", "open"):
            for g in self.gaps.list(status=status):
                if status == "waiting" and g.next_try > now:
                    continue
                return g
        return None

    def step(self) -> dict:
        """Learn about (or practise) ONE gap, inside every limit. Returns what happened."""
        if not self.switch.on():
            return {"did": "off"}
        if self.gaps.count("gaps") >= self.daily_gaps:
            return {"did": "daily_gap_limit"}
        if not self._call_ok():
            return {"did": "daily_call_limit"}
        self.collect_academy()
        self.collect_mizan()
        g = self.due()
        if g is None:
            return {"did": "nothing"}
        self._halted = ""
        self.gaps.bump("gaps")
        from .academy import AcademyError
        try:
            if g.status == "open":
                return self._learn(g)
            if not self.sandbox_ok():
                return {"did": "stopped", "why": "practice runs only inside Othman's isolated sandbox", "gap": g.id}
            return self._practise(g)
        except (LearningError, AcademyError) as e:
            return {"did": "stopped", "why": getattr(self, "_halted", "") or str(e), "gap": g.id}

    def _learn(self, g: Gap) -> dict:
        from .retrieve import search_knowledge
        hits = search_knowledge(g.text, library=self.library, notes=self.notes, model=None, k=5) \
            if (self.library is not None or self.notes is not None) else []
        if not hits:
            g.status = "no_source"
            g.detail["why"] = "no source in the library or notes covers this gap"
            self.gaps.save(g)
            return {"did": "no_source", "gap": g.id}
        if not self.switch.on():
            raise LearningError("learning was switched off")
        if not self._call_ok():
            raise LearningError("daily model-call limit reached")
        self.gaps.bump("calls")
        srcs = [{"n": i + 1, "id": h.book_id, "title": h.title, "where": h.locator, "text": str(h.text)[:900]}
                for i, h in enumerate(hits)]
        raw = self._model().complete_json(_LEARN_SYSTEM, json.dumps({"gap": g.text, "detail": g.detail,
                                                                       "sources": srcs}, ensure_ascii=False),
                                          max_tokens=900, temperature=0)
        try:
            out = json.loads(raw)
        except (TypeError, ValueError):
            out = {}
        used = [s for s in srcs if s["n"] in (out.get("used") or [])]
        if not used:
            g.status = "no_source"
            g.detail["why"] = "the sources did not cover it"
            self.gaps.save(g)
            return {"did": "no_source", "gap": g.id}
        from . import sites
        allowed = sites.allowed_hosts()
        for host in out.get("other_sites") or []:
            h = str(host).strip().lower().removeprefix("https://").removeprefix("http://").split("/")[0]
            if h and h not in allowed and re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", h):
                self.gaps.suggest_host(h, f"for gap #{g.id}: {g.text[:120]}", g.id)   # a suggestion, never an addition
        task = self._match_task(g, out)
        code = str(out.get("code") or "")[:4000]
        steps = [str(out.get("summary_ar") or "")[:600], str(out.get("lesson") or "")[:600]]
        bad = unsafe_code(code)
        if bad:
            code = ""                                     # never kept, never run
            steps.append(f"(الكود المقترح انحذف: فيه «{bad}» وهاد ممنوع)")
        # practice:<task> (NOT academy:<task>): exam credit can never promote a self-learned skill
        skill = sk.Skill(name=f"learned-gap-{g.id}", problem=g.text, steps=steps, code=code, origin="task",
                         worked_when="learned from: " + ", ".join(s["id"] or s["title"] for s in used)[:280],
                         tags=["learned", f"gap:{g.id}"] + ([f"practice:{task}"] if task else []))
        self.skills.save(skill)                           # UNTESTED (or LEARNED without code): never used in answers
        g.skill, g.task = skill.id, task
        g.status = "learned" if task else "needs_task"
        g.detail["sources"] = [s["id"] or s["title"] for s in used]
        self.gaps.save(g)
        return {"did": "learned", "gap": g.id, "skill": skill.id, "task": task}

    def _match_task(self, g: Gap, out: dict) -> str:
        if g.detail.get("task"):
            return g.detail["task"]                       # an academy gap already names its task
        words = _tokens(g.text)                           # the gap alone: the model cannot steer itself to an easy task
        best, score = "", 0
        for t in self.academy.task_catalog():
            s = len(words & _tokens(" ".join([t["title"], t["topic"], t["brief"]])))
            if s > score:
                best, score = t["id"], s
        return best if score >= 2 else ""

    def _practise(self, g: Gap) -> dict:
        from .academy import model_name
        skill = self.skills.get(g.skill)
        res = self.academy.practice(g.task, self._counted_solver(), model_name=model_name(self._model()),
                                    ref=f"gap:{g.id}", max_attempts=MAX_ATTEMPTS)
        if self._halted and not res["passed"]:
            # stopped part-way (off switch or daily limit): the attempts made stay in the ledger, but an interrupted
            # practice is not a verdict, so the skill and the gap keep their state
            return {"did": "stopped", "why": self._halted, "gap": g.id}
        if skill is not None:
            skill.code = res["last_code"] or skill.code
            if res["passed"]:
                skill.tested_code_sha, skill.tested_at = skill.code_sha, _iso(self.clock())
                skill.failed_code_sha, skill.failed_at = "", ""
                skill.worked_when = f"practice task {g.task} passed hidden tests ({res['refs'][-1]})"
            else:
                skill.failed_code_sha, skill.failed_at = skill.code_sha, _iso(self.clock())
                skill.tested_code_sha, skill.tested_at = "", ""
                skill.steps = (skill.steps + [f"diagnosis: {res['diagnosis'][:300]}", f"fix: {res['fix'][:300]}"])[:12]
            self.skills.save(skill, keep_test=True)
        g.attempts += res["attempts"]
        if res["passed"] and skill is not None and callable(self.send):
            try:                                          # explicit owner visibility: nothing is used before his OK
                self.send(f"🧩 مهارة تعلّمتها لحالي نجحت باختبار مخفي: {skill.name}\n"
                          f"المشكلة: {skill.problem[:200]}\n"
                          "ما رح أستعملها بأجوبتي قبل ما توافق عليها (/learning approve " + skill.id + ").")
            except Exception:
                pass
        if res["passed"]:
            g.status, g.next_try = "tested", ""
        else:
            g.status = "waiting"                          # 3 attempts used: try again tomorrow
            g.next_try = _iso(self.clock() + timedelta(days=1))
            g.detail["last_diagnosis"] = res["diagnosis"][:300]
        self.gaps.save(g)
        return {"did": "tested" if res["passed"] else "failed", "gap": g.id, "attempts": res["attempts"]}

    # ------------------------------------------------ weekly report
    def report(self, *, days: int = 7) -> str:
        from .academy import model_name
        since = _iso(self.clock() - timedelta(days=days))
        prev = _iso(self.clock() - timedelta(days=2 * days))
        new = self.gaps.list(since=since)
        by_src = {s: sum(1 for g in new if g.source == s) for s in SOURCES}
        tested = [g for g in self.gaps.list(status="tested") if g.updated_at >= since]
        failed = [g for g in self.gaps.list(status="waiting") if g.updated_at >= since]
        name = model_name(self._model()) if self.model is not None else ""
        now_cal = self.academy.practice_calibration(name, since=since) if name else {"brier": None}
        old = [r for r in self.academy.ledger.records("task_attempt", "practice")
               if r["model"] == name and prev <= r["ts"] < since]
        trend = "ما في مقارنة لسا"
        if now_cal["brier"] is not None and old:
            from .scoring import brier
            b_old = brier([0.5 if r["result"].get("p_pass") is None else r["result"]["p_pass"] for r in old],
                          [bool(r["result"]["all_passed"]) for r in old])
            trend = ("تحسّنت" if now_cal["brier"] < b_old - 0.01 else "تراجعت" if now_cal["brier"] > b_old + 0.01
                     else "ثابتة")
        lines = ["📚 تقرير التعلّم الأسبوعي",
                 f"فجوات جديدة: {len(new)} (ما بعرف {by_src['idk']}، أكاديمية {by_src['academy']}، "
                 f"تصحيحاتك {by_src['correction']}، ميزان {by_src['mizan']}، الرادار {by_src['radar']})",
                 "صارت مختبرة: " + ("، ".join(f"#{g.id}" for g in tested) if tested else "ولا وحدة"),
                 "فشلت وبتستنى إعادة: " + ("، ".join(f"#{g.id}" for g in failed) if failed else "ولا وحدة"),
                 f"معايرتي بالتدريب: {trend}"]
        sugg = self.gaps.suggestions()
        if sugg:
            lines.append("مواقع بقترحها عليك (ما انضافت): " + "، ".join(s["host"] for s in sugg[:5]))
        return "\n".join(lines)


def due_weekly_report(learner: "Learner", now: datetime | None = None) -> bool:
    """Sunday from 20:00 (Jerusalem time), once a week."""
    from .tasks import local_tz
    local = (now or learner.clock()).astimezone(local_tz())
    if local.weekday() != 6 or local.hour < 20:
        return False
    return learner.gaps.count("weekly_report", local.strftime("%Y-%m-%d")) == 0


def run_loop(learner: "Learner | None", *, send, stop: threading.Event, interval: float = 900.0, gate=None,
             extra=()) -> None:
    """The background learner: one step every interval seconds while switched on, and the weekly report.

    gate (callable -> bool) is the single-runner guard: the step runs only while it says yes (leader lease and/or
    the host-wide autonomy lock), so two processes or two hosts never learn on the same data at once. extra are
    more callables run on each allowed tick (the daily reflection)."""
    while not stop.is_set():
        try:
            if gate is not None and not gate():
                stop.wait(interval)
                continue
            for fn in extra:
                try:
                    fn()
                except Exception as e:
                    log.warning("autonomy extra step failed (%s)", type(e).__name__)
            if learner is not None and learner.switch.on():
                r = learner.step()
                if r.get("did") not in ("off", "nothing", "daily_gap_limit", "daily_call_limit"):
                    log.info("self-learning: %s", r)
            if learner is not None and due_weekly_report(learner):
                learner.gaps.bump("weekly_report")
                send(learner.report())
        except Exception as e:                            # the learner must never take the bot down
            log.warning("self-learning step failed (%s)", type(e).__name__)
        stop.wait(interval)


def default_paths(env=None) -> tuple[Path, Path]:
    from .paths import app_data_dir
    d = app_data_dir(env)
    return d / "learning.sqlite3", d / "learning_switch.json"
