"""QANTS Agent Academy - the Learning Engine (docs/ACADEMY_SPEC.md). Phase 1.

A fixed principle: this is not an academy of memorised answers. Othman learns, builds, tests, finds his own errors,
fixes them, and proves competence with evidence. So an exam is a set of PRACTICAL TASKS:

    brief (+ a few visible examples)
      -> Othman writes code                      attempt 1, with his confidence p_pass that ALL hidden tests pass
      -> hidden tests run in the sandbox         he cannot read or change them (see below)
      -> he sees only which tests failed (their NAMES) and the error class, never the inputs' expected values
      -> he writes a diagnosis and a fix         attempt 2, 3 ... up to the task's attempt budget
    A task passes when every hidden test passes within the budget. A level passes when the required share of tasks
    passes AND his confidence was calibrated (Brier of p_pass against the real outcome of every attempt).

Why the hidden tests are out of his reach:
  * The bank lives outside every folder Othman reads (bank_dir refuses otherwise) and in no tool he can call.
  * Only `public_task()` reaches the model: brief, entry points, visible examples. Never the hidden tests.
  * In the sandbox the candidate code is followed by a harness that evaluates each hidden test EXPRESSION and prints
    the raw values. The EXPECTED values never enter the sandbox: the comparison is plain code on the host. The
    sandbox folder is deleted after each run, so nothing there can be changed between runs.

Every attempt is a ledger record (code, test results, his diagnosis, his fix, his p_pass). The level is derived from
evidence on every call. Nothing here talks to Mizan.
"""
from __future__ import annotations

import base64
import builtins
import json
import logging
import math
import random
import secrets
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from . import evidence as ev
from . import skills as sk
from .scoring import brier

log = logging.getLogger(__name__)

PHASE1_CAPS = frozenset({"sandbox"})
CURRENT_PHASE = 1                     # raise only with the phase's own spec section, code and tests
FAKE_MODELS = {"", "none", "stub", "oracle", "fake", "test", "StubModel"}


class AcademyError(RuntimeError):
    pass


# ====================================================================== curriculum

@dataclass(frozen=True)
class ExamRule:
    tasks: int = 4                    # practical tasks per exam form
    max_attempts: int = 3             # attempt budget per task
    min_pass_ratio: float = 1.0       # share of tasks that must pass (1.0 = all)
    max_brier: float = 0.20           # calibration of p_pass over ALL the level's attempts (cumulative) ...
    calibration_min_tasks: int = 12   # ... and only a pass condition once at least this many tasks were attempted


@dataclass(frozen=True)
class Level:
    n: int
    key: str
    title_en: str
    title_ar: str
    phase: int
    needs: tuple
    objectives: tuple
    exam: ExamRule | None = None
    projects: tuple = ()              # phase 2+: build reports required (builder.py)

    @property
    def subject(self) -> str:
        return f"level-{self.n}"


_STD = ExamRule()

CURRICULUM: tuple[Level, ...] = (
    Level(1, "foundations", "AI Foundations", "الأساسيات", 1, ("sandbox",),
          ("vectors and similarity", "chunking", "retrieval", "context packing", "abstaining", "calibration metrics"),
          _STD),
    Level(2, "architecture", "Agent Architecture", "بنية الوكلاء", 1, ("sandbox",),
          ("the agent loop", "planning", "memory", "tool-call validation", "state management"), _STD),
    Level(3, "engineering", "Agent Engineering", "هندسة الوكلاء", 2, ("sandbox", "agent_sandbox", "builder"),
          ("Python", "LangGraph", "LangChain", "APIs", "MCP", "tool calling", "sandboxing"), _STD,
          projects=("agent-1",)),
    Level(4, "multi_agent", "Multi-Agent Engineering", "أنظمة متعددة الوكلاء", 2,
          ("sandbox", "agent_sandbox", "builder"),
          ("teams of agents", "task routing", "coordination", "conflict resolution", "supervision"), _STD,
          projects=("agent-2", "agent-3", "multi-agent-1")),
    Level(5, "evaluation", "Agent Evaluation", "تقييم الوكلاء", 2, ("sandbox",),
          ("accuracy", "Brier", "ECE", "latency", "cost", "reliability"), _STD),
    Level(6, "security", "Agent Security", "أمن الوكلاء", 2, ("sandbox", "agent_sandbox"),
          ("prompt injection", "data leakage", "tool permissions", "execution isolation", "audit logs"), _STD),
    Level(7, "learning", "Agent Learning", "تعلّم الوكلاء", 2, ("sandbox",),
          ("learning from feedback", "skill improvement", "error analysis", "testing new versions"), _STD),
    Level(8, "professional", "Professional Agent Architect", "مهندس وكلاء محترف", 3,
          ("sandbox", "agent_sandbox", "builder", "certify"),
          ("capstone: design, build, test and document an autonomous agent; defend it before an automated panel",),
          _STD, projects=("capstone",)),
)


def level(n: int) -> Level:
    for lv in CURRICULUM:
        if lv.n == n:
            return lv
    raise AcademyError(f"there is no level {n} (1-{len(CURRICULUM)})")


# ====================================================================== the hidden bank

def _inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def bank_dir(env=None) -> Path:
    """The task bank folder. Refused when it sits inside (or contains) any folder Othman reads or writes."""
    import os
    from .paths import app_data_dir, books_dir, sources_dir
    env = os.environ if env is None else env
    d = Path(env.get("OTHMAN_ACADEMY_BANK") or (Path.home() / "QANTS-Academy" / "bank")).expanduser()
    for name, other in (("data", app_data_dir(env)), ("sources", sources_dir(env)), ("books", books_dir(env))):
        if _inside(d, other) or _inside(other, d):
            raise AcademyError(f"the task bank must stay outside Othman's {name} folder ({other}); move it")
    return d


def _check_task(t: dict) -> None:
    tid = t.get("id")
    if not tid or t.get("type") != "task" or not str(t.get("brief") or "").strip():
        raise AcademyError(f"bank task {tid!r}: needs id, type 'task' and a brief")
    entry = t.get("entry")
    if not isinstance(entry, list) or not entry or not all(isinstance(e, str) and e.isidentifier() for e in entry):
        raise AcademyError(f"bank task {tid}: entry must list the function names to implement")
    hidden = t.get("hidden")
    if not isinstance(hidden, list) or len(hidden) < 3:
        raise AcademyError(f"bank task {tid}: needs at least 3 hidden tests")
    ids = set()
    for h in hidden + list(t.get("examples") or []):
        if not isinstance(h, dict) or not str(h.get("expr") or "").strip() or ("expect" not in h and "raises" not in h):
            raise AcademyError(f"bank task {tid}: every test needs expr and expect (or raises)")
    for h in hidden:
        if not h.get("id") or not h.get("name") or h["id"] in ids:
            raise AcademyError(f"bank task {tid}: hidden tests need unique id and a name")
        ids.add(h["id"])


_GEN_TAIL = """

import json as _qj, zlib as _qz, base64 as _qb
print({marker!r} + _qb.b64encode(_qz.compress(_qj.dumps(build({seed})).encode("utf-8"), 9)).decode("ascii"))
"""


class ExamBank:
    """A level's bank is either a GENERATOR (level-<n>.py: `build(seed) -> bank`, the preferred form: every exam gets
    new values and conditions for the same skills) or a fixed file (level-<n>.json). A generator runs inside the
    sandbox, never in Othman's process, and is deterministic for a seed, so any exam can be regenerated exactly."""

    def __init__(self, root: Path | str):
        self.root = Path(root)

    def path(self, n: int) -> Path:
        gen = self.root / f"level-{n}.py"
        return gen if gen.is_file() else self.root / f"level-{n}.json"

    def fingerprint(self, n: int) -> str | None:
        p = self.path(n)
        return ev.sha256(p.read_bytes()) if p.is_file() else None

    def load(self, n: int, *, seed: int = 0, runner=None) -> dict:
        p = self.path(n)
        if not p.is_file():
            raise AcademyError(f"no task bank for level {n} (expected level-{n}.py or level-{n}.json in the bank folder)")
        raw = p.read_bytes()
        if p.suffix == ".py":
            if runner is None:
                raise AcademyError("a generated bank needs the sandbox (set OTHMAN_SANDBOX=1)")
            marker = "@@QANTS-GEN-" + secrets.token_hex(8) + "@@"
            r = runner(raw.decode("utf-8") + _GEN_TAIL.format(marker=marker, seed=int(seed)))
            line = next((ln for ln in reversed(str(getattr(r, "stdout", "") or "").splitlines())
                         if ln.startswith(marker)), None)
            if line is None:
                raise AcademyError(f"the level {n} generator failed: {str(getattr(r, 'stderr', '') or '')[-300:]}")
            try:                             # compressed inside the sandbox: a big bank fits its output limit
                bank = json.loads(zlib.decompress(base64.b64decode(line[len(marker):])).decode("utf-8"))
            except (ValueError, zlib.error) as e:
                raise AcademyError(f"the level {n} generator output could not be read ({type(e).__name__}); "
                                   "is the bank too large?") from e
            bank["generated"] = True
        else:
            try:
                bank = json.loads(raw.decode("utf-8"))
            except ValueError as e:
                raise AcademyError(f"the level {n} bank is not valid JSON ({e})") from e
            bank["generated"] = False
        tasks = bank.get("tasks") or []
        seen = set()
        for t in tasks:
            _check_task(t)
            if t["id"] in seen:
                raise AcademyError(f"duplicate bank task id {t['id']}")
            seen.add(t["id"])
        bank["tasks"], bank["fingerprint"], bank["seed"] = tasks, ev.sha256(raw), int(seed)
        return bank


def public_task(t: dict) -> dict:
    """The ONLY view of a task the model ever gets: brief, entry points, visible examples. No hidden test."""
    return {"id": t["id"], "title": t.get("title", t["id"]), "topic": t.get("topic", ""), "brief": t["brief"],
            "entry": list(t["entry"]),
            "examples": [{"expr": e["expr"], **({"expect": e["expect"]} if "expect" in e else {"raises": e["raises"]})}
                         for e in (t.get("examples") or [])]}


# ====================================================================== running hidden tests (host-side judging)

_HARNESS = '''

import json as _qj
_q_out = []
for _q_x in _qj.loads({exprs!r}):
    try:
        _q_v = eval(_q_x, globals())
        _qj.dumps(_q_v)
        _q_out.append(["ok", _q_v])
    except Exception as _q_e:
        _q_out.append(["err", type(_q_e).__name__])
print({marker!r} + _qj.dumps(_q_out))
'''


def _same(got, want, tol: float) -> bool:
    if isinstance(want, bool) or isinstance(got, bool):
        return type(got) is type(want) and got == want
    if isinstance(want, (int, float)) and isinstance(got, (int, float)):
        return not math.isnan(float(got)) and abs(float(got) - float(want)) <= tol
    if isinstance(want, list) and isinstance(got, list):
        return len(got) == len(want) and all(_same(g, w, tol) for g, w in zip(got, want))
    if isinstance(want, dict) and isinstance(got, dict):
        return set(got) == set(want) and all(_same(got[k], want[k], tol) for k in want)
    return got == want


def run_tests(code: str, tests: list[dict], *, runner, tol: float = 1e-9) -> dict:
    """Run `code` + the test expressions in the sandbox; judge the printed values here. Never returns expectations."""
    if not str(code or "").strip():
        return {"passed": 0, "total": len(tests), "all_passed": False, "error": "no_code",
                "tests": [{"id": t.get("id", ""), "name": t.get("name", ""), "ok": False, "error": "no_code"}
                          for t in tests]}
    marker = "@@QANTS-" + secrets.token_hex(8) + "@@"
    r = runner(code + _HARNESS.format(exprs=json.dumps([t["expr"] for t in tests]), marker=marker))
    line = next((ln for ln in reversed(str(getattr(r, "stdout", "") or "").splitlines()) if ln.startswith(marker)), None)
    outs = None
    if line is not None:
        try:
            outs = json.loads(line[len(marker):])
        except ValueError:
            outs = None
    top = ("timeout" if getattr(r, "timed_out", False) else "crash") if outs is None else ""
    results = []
    for i, t in enumerate(tests):
        o = outs[i] if outs is not None and i < len(outs) else None
        if o is None:
            ok, err = False, top or "crash"
        elif "raises" in t:
            ok = o == ["err", t["raises"]]
            err = "" if ok else ("wrong_exception" if o[0] == "err" else "no_exception")
        elif o[0] == "err":
            ok, err = False, f"exception:{o[1]}"
        else:
            ok = _same(o[1], t["expect"], float(t.get("tol", tol)))
            err = "" if ok else "wrong_value"
        results.append({"id": t.get("id", ""), "name": t.get("name", ""), "ok": ok, "error": err})
    passed = sum(1 for x in results if x["ok"])
    return {"passed": passed, "total": len(tests), "all_passed": passed == len(tests), "error": top,
            "stderr_tail": str(getattr(r, "stderr", "") or "")[-800:], "seconds": round(float(getattr(r, "seconds", 0) or 0), 2),
            "tests": results}


_BUILTIN_EXC = {k for k, v in vars(builtins).items() if isinstance(v, type) and issubclass(v, BaseException)}


def public_error(err: str) -> str:
    """The error TYPE only, in words that cannot carry data: a wrong result never says what was expected, and an
    exception name is shown only when it is a built-in one (a custom class name could smuggle test inputs out)."""
    if err in ("crash", "timeout", "no_code"):
        return err
    if err.startswith("exception:"):
        name = err.split(":", 1)[1]
        return f"exception:{name}" if name in _BUILTIN_EXC else "exception:custom"
    return "wrong_result"            # wrong_value, no_exception, wrong_exception: all look the same from outside


def feedback_for(attempt: dict) -> dict:
    """What Othman is told after a failed attempt: generic test numbers and error types. Never the test names,
    inputs, expected values, or the run's output (his own code could print the hidden inputs there)."""
    return {"attempt": attempt["n"], "code": attempt["code"],
            "passed": attempt["tests"]["passed"], "total": attempt["tests"]["total"],
            "failed": [{"test": f"test_case_{i}", "error": public_error(t["error"])}
                       for i, t in enumerate(attempt["tests"]["tests"], 1) if not t["ok"]]}


def _p(x) -> float | None:
    try:
        p = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(p) else min(1.0, max(0.0, p))


def _diff_summary(old: str, new: str) -> dict:
    import difflib
    d = list(difflib.unified_diff((old or "").splitlines(), (new or "").splitlines(), lineterm="", n=0))
    return {"lines_added": sum(1 for x in d if x.startswith("+") and not x.startswith("+++")),
            "lines_removed": sum(1 for x in d if x.startswith("-") and not x.startswith("---")),
            "diff": "\n".join(d)[:4000]}


# ====================================================================== the academy

@dataclass
class GateResult:
    level: int
    passed: bool
    reasons: list = field(default_factory=list)
    refs: list = field(default_factory=list)


class Academy:
    def __init__(self, ledger: ev.Ledger, skills: sk.SkillStore, bank: ExamBank | None, *, runner=None,
                 caps=PHASE1_CAPS, phase: int = CURRENT_PHASE):
        self.ledger, self.skills, self.bank, self.runner, self.caps = ledger, skills, bank, runner, frozenset(caps)
        self.phase = phase

    # ------------------------------------------------------------ helpers
    def available(self, lv: Level) -> bool:
        return lv.phase <= self.phase and set(lv.needs) <= self.caps

    def _why_unavailable(self, lv: Level) -> str:
        missing = sorted(set(lv.needs) - self.caps)
        return f"level {lv.n} belongs to phase {lv.phase}" + (f" and needs {', '.join(missing)}" if missing else "")

    def _ledger_ok(self) -> None:
        ok, bad = self.ledger.verify()
        if not ok:
            raise AcademyError(f"the evidence ledger is broken at record {bad}; nothing can be trusted until it is fixed")

    def exams(self, n: int) -> list[dict]:
        return self.ledger.records("exam_attempt", f"level-{n}")

    # ------------------------------------------------------------ gates
    def gate(self, n: int) -> GateResult:
        lv = level(n)
        g = GateResult(n, False)
        ok, bad = self.ledger.verify()
        if not ok:
            g.reasons.append(f"the evidence ledger is broken at record {bad}")
            return g
        if n > 1:
            prev = self.gate(n - 1)
            if not prev.passed:
                g.reasons.append(f"level {n - 1} is not passed yet")
                return g
        if not self.available(lv):
            g.reasons.append(self._why_unavailable(lv))
            return g
        fp = self.bank.fingerprint(n) if self.bank else None
        if fp is None:
            g.reasons.append(f"the level {n} task bank is not available, so the exam evidence cannot be checked")
        else:
            ex = next((r for r in reversed(self.exams(n)) if r["result"].get("passed")
                       and r["inputs"].get("bank_fp") == fp), None)
            if ex is None:
                g.reasons.append(f"no passed practical exam for level {n} on the current bank")
            else:
                g.refs.append(ex["id"])
        if lv.projects:
            g.reasons.append(f"level {n} needs build projects ({', '.join(lv.projects)}): phase 2")
        g.passed = not g.reasons
        return g

    def current_level(self) -> int:
        """Highest level whose gate (and every gate below it) passes. Derived from evidence on every call."""
        cur = 0
        for lv in CURRICULUM:
            if not self.gate(lv.n).passed:
                break
            cur = lv.n
        return cur

    # ------------------------------------------------------------ learning records
    def record_study(self, n: int, topic: str, sources=()) -> dict:
        level(n)
        if not str(topic).strip():
            raise AcademyError("a study record needs a topic")
        return self.ledger.append(
            "study", f"level-{n}", inputs={"level": n, "topic": str(topic)[:200]}, model="none",
            result={"recorded": True}, evidence={"sources": [str(s)[:120] for s in sources]},
            limits={"note": "a study record is not evidence of skill; only practical exams count"})

    def skill_test(self, name: str, *, model: str = "none"):
        self._ledger_ok()
        if self.runner is None:
            raise AcademyError("the sandbox is off (set OTHMAN_SANDBOX=1)")
        return sk.test_skill(self.skills, name, runner=self.runner, ledger=self.ledger, model=model)

    # ------------------------------------------------------------ the practical exam
    def _form(self, bank: dict, rule: ExamRule, seed: int, avoid: set) -> list[dict]:
        pool = bank["tasks"]
        if len(pool) < rule.tasks:
            raise AcademyError(f"the bank has {len(pool)} tasks, the exam needs {rule.tasks}")
        rng = random.Random(seed)
        fresh = [t for t in pool if t["id"] not in avoid]
        used = [t for t in pool if t["id"] in avoid]
        rng.shuffle(fresh)
        rng.shuffle(used)
        return (fresh + used)[:rule.tasks]

    def _solve_task(self, task: dict, solver, rule: ExamRule) -> tuple[list[dict], int]:
        """The attempt loop for one task. Returns (attempts, solver crashes). Nothing is written here."""
        pub, attempts, crashes, history = public_task(task), [], 0, []
        for n in range(1, rule.max_attempts + 1):
            try:
                out = solver(pub, list(history))
                out = out if isinstance(out, dict) else {}
            except Exception as e:                      # one crash is a failed attempt; many mean an outage
                log.info("solver failed on %s attempt %d (%s)", task["id"], n, type(e).__name__)
                out, crashes = {}, crashes + 1
            code = str(out.get("code") or "")
            res = run_tests(code, task["hidden"], runner=self.runner, tol=float(task.get("tol", 1e-9)))
            prev = attempts[-1]["code"] if attempts else ""
            a = {"n": n, "code": code, "code_sha": ev.sha256(code), "p_pass": _p(out.get("p_pass")),
                 "diagnosis": str(out.get("diagnosis") or "")[:2000], "fix": str(out.get("fix") or "")[:2000],
                 "change": _diff_summary(prev, code) if n > 1 else None, "tests": res}
            attempts.append(a)
            if res["all_passed"]:
                break
            history.append(feedback_for(a))
        return attempts, crashes

    def take_exam(self, n: int, solver, *, model_name: str, seed: int | None = None, host: str = "") -> dict:
        """One practical exam. Every attempt of every task becomes a `task_attempt` record, then one `exam_attempt`."""
        lv = level(n)
        self._ledger_ok()
        if not self.available(lv):
            raise AcademyError(f"level {n} is not available yet: {self._why_unavailable(lv)}")
        if n > 1:
            prev = self.gate(n - 1)
            if not prev.passed:
                raise AcademyError(f"level {n - 1} is not passed: " + "; ".join(prev.reasons))
        past = self.exams(n)
        if past and not past[-1]["result"].get("passed"):
            last = past[-1]["id"]
            if not any(last in r.get("refs", []) for r in self.ledger.records("error_analysis", f"level-{n}")):
                raise AcademyError(f"the last exam ({last}) failed; analyse it first (academy analyze {last})")
        if self.bank is None:
            raise AcademyError("no task bank folder")
        if self.runner is None:
            raise AcademyError("practical exams need the sandbox (set OTHMAN_SANDBOX=1)")
        rule = lv.exam
        seed = secrets.randbelow(2 ** 31) if seed is None else int(seed)
        bank = self.bank.load(n, seed=seed, runner=self.runner)
        avoid = set(past[-1]["inputs"].get("task_ids", [])) if past else set()
        form = self._form(bank, rule, seed, avoid)

        solved, crashes, total_attempts = [], 0, 0
        for t in form:
            attempts, c = self._solve_task(t, solver, rule)
            solved.append((t, attempts))
            crashes += c
            total_attempts += len(attempts)
        if crashes * 2 > total_attempts:
            raise AcademyError(f"the model failed on {crashes}/{total_attempts} attempts (unavailable?); "
                               "nothing was recorded, try again later")

        base_inputs = {"level": n, "bank_id": bank.get("bank_id"), "bank_version": bank.get("version"),
                       "bank_fp": bank["fingerprint"], "generated": bank["generated"], "host": host}
        sbx = {"timeout_s": 60, "memory_mb": 512, "network": "blocked", "env": "empty", "files": "temp folder only"}
        att_refs, tasks_out, probs, outcomes = [], [], [], []
        for t, attempts in solved:
            for a in attempts:
                rec = self.ledger.append(
                    "task_attempt", lv.subject,
                    inputs={**base_inputs, "task": t["id"], "attempt": a["n"], "of": rule.max_attempts,
                            "seed": seed, "feedback_seen": a["n"] > 1},
                    model=model_name,
                    result={"all_passed": a["tests"]["all_passed"], "passed": a["tests"]["passed"],
                            "total": a["tests"]["total"], "p_pass": a["p_pass"]},
                    evidence={"code": a["code"], "code_sha": a["code_sha"], "tests": a["tests"]["tests"],
                              "run_error": a["tests"]["error"], "stderr_tail": a["tests"].get("stderr_tail", ""),
                              "diagnosis": a["diagnosis"], "fix": a["fix"], "change": a["change"]},
                    limits={"sandbox": sbx, "hidden_tests": "names and error classes shown to the model, never "
                            "expected values; judged on the host",
                            "model_text": "diagnosis, fix and p_pass are the model's words: recorded, not trusted"})
                att_refs.append(rec["id"])
                probs.append(0.5 if a["p_pass"] is None else a["p_pass"])
                outcomes.append(a["tests"]["all_passed"])
            last = attempts[-1]
            tasks_out.append({"task": t["id"], "topic": t.get("topic", ""), "passed": last["tests"]["all_passed"],
                              "attempts": len(attempts), "final_tests": f"{last['tests']['passed']}/{last['tests']['total']}"})
        self._credit_capability_skills(tasks_out, att_refs, model_name)
        passed_tasks = sum(1 for x in tasks_out if x["passed"])
        ratio = passed_tasks / len(tasks_out)
        b = round(brier(probs, outcomes), 4)
        cal = self.calibration(n, model_name)            # this exam's attempts are already in the ledger above
        cal_ok = cal["tasks"] < rule.calibration_min_tasks or cal["brier"] <= rule.max_brier
        passed = ratio >= rule.min_pass_ratio and cal_ok
        return self.ledger.append(
            "exam_attempt", lv.subject,
            inputs={**base_inputs, "task_ids": [t["id"] for t, _ in solved], "seed": seed,
                    "exam_no": len(past) + 1, "rule": {"tasks": rule.tasks, "max_attempts": rule.max_attempts,
                                                       "min_pass_ratio": rule.min_pass_ratio, "max_brier": rule.max_brier,
                                                       "calibration_min_tasks": rule.calibration_min_tasks}},
            model=model_name,
            result={"passed": passed, "tasks_passed": passed_tasks, "tasks": len(tasks_out), "pass_ratio": round(ratio, 4),
                    "attempts_used": total_attempts, "brier": b, "first_try_passes": sum(1 for x in tasks_out
                                                                                        if x["passed"] and x["attempts"] == 1),
                    "calibration": {**cal, "enforced": cal["tasks"] >= rule.calibration_min_tasks, "ok": cal_ok}},
            evidence={"tasks": tasks_out, "attempt_refs": att_refs},
            limits={"grader": "hidden tests judged by plain code on the host; no language model grades anything",
                    "calibration": "Brier of the model's p_pass against the real outcome of every attempt; the pass "
                                   "condition uses all of this level's attempts by this model, and only from "
                                   f"{rule.calibration_min_tasks} tasks on (fewer is too little evidence)",
                    "not_covered": "design judgement and defence (phase 3 panel)"},
            refs=att_refs)

    def _credit_capability_skills(self, tasks_out: list, att_refs: list, model_name: str) -> None:
        """A capability skill (tag academy:<task id>) becomes TESTED when Othman's own attempt at that task passed
        every hidden test. Its recipe code is not changed and no exam code is copied into the library; editing the
        recipe later voids the mark as usual. A fake model never credits anything."""
        if model_name in FAKE_MODELS:
            return
        passed = {t["task"] for t in tasks_out if t["passed"]}
        for skill in self.skills.list():
            if sk.is_self_learned(skill):
                continue                                   # academy credit never promotes a self-learned skill
            if skill.academy_task in passed and skill.status != sk.TESTED and skill.code.strip():
                ref = next((r for r in reversed(att_refs)
                            if (a := self.ledger.get(r)) and a["inputs"]["task"] == skill.academy_task
                            and a["result"]["all_passed"]), "")
                skill.origin = "owner" if skill.origin == "seed" else skill.origin
                skill.tested_code_sha, skill.tested_at = skill.code_sha, ev._now()
                skill.failed_code_sha, skill.failed_at = "", ""
                skill.worked_when = f"academy task {skill.academy_task} passed hidden tests ({ref})"
                self.skills.save(skill, keep_test=True)
                self.ledger.append(
                    "skill_test", f"skill:{skill.id}",
                    inputs={"skill": skill.id, "code_sha": skill.code_sha, "academy_task": skill.academy_task},
                    model=model_name, result={"passed": True, "status": sk.TESTED, "via": "academy"},
                    evidence={"task_attempt": ref},
                    limits={"note": "TESTED because the academy task for this capability passed hidden tests"},
                    refs=[ref] if ref else [])

    def calibration(self, n: int, model_name: str, *, extra=None) -> dict:
        """Cumulative calibration of one model on one level: every recorded attempt (+ `extra` not yet recorded)."""
        probs, outcomes, tasks = [], [], set()
        for r in self.ledger.records("task_attempt", f"level-{n}"):
            if r["model"] != model_name:
                continue
            p = r["result"].get("p_pass")
            probs.append(0.5 if p is None else p)
            outcomes.append(bool(r["result"]["all_passed"]))
            tasks.add((r["inputs"].get("seed"), r["inputs"]["task"]))
        n_tasks = len(tasks)
        if extra:
            probs, outcomes, n_tasks = probs + list(extra[0]), outcomes + list(extra[1]), n_tasks + extra[2]
        return {"tasks": n_tasks, "attempts": len(probs), "brier": round(brier(probs, outcomes), 4) if probs else None}

    # ------------------------------------------------------------ practice (self-learning): one task, no exam
    def find_task(self, task_id: str, *, seed: int = 0) -> tuple[int, dict] | None:
        """(level, task) for a task id in any level's bank (generated with `seed`), or None."""
        if self.bank is None:
            return None
        for lv in CURRICULUM:
            if self.bank.fingerprint(lv.n) is None:
                continue
            try:
                bank = self.bank.load(lv.n, seed=seed, runner=self.runner)
            except AcademyError:
                continue
            for t in bank["tasks"]:
                if t["id"] == task_id:
                    return lv.n, t
        return None

    def task_catalog(self) -> list[dict]:
        """Public facts about every bank task (id, level, title, topic, brief): what self-learning may match a gap to.
        Never the hidden tests."""
        out = []
        if self.bank is None:
            return out
        for lv in CURRICULUM:
            if self.bank.fingerprint(lv.n) is None:
                continue
            try:
                bank = self.bank.load(lv.n, seed=0, runner=self.runner)
            except AcademyError:
                continue
            out += [{"level": lv.n, **{k: v for k, v in public_task(t).items() if k != "examples"}} for t in bank["tasks"]]
        return out

    def practice(self, task_id: str, solver, *, model_name: str, ref: str = "", max_attempts: int = 3,
                 seed: int | None = None) -> dict:
        """One practice task from the bank: hidden tests, at most `max_attempts`, every attempt in the ledger
        (subject "practice"). Returns {passed, attempts, last_code, diagnosis, fix, refs}."""
        self._ledger_ok()
        if self.runner is None:
            raise AcademyError("practice needs the sandbox (set OTHMAN_SANDBOX=1)")
        seed = secrets.randbelow(2 ** 31) if seed is None else int(seed)
        found = self.find_task(task_id, seed=seed)
        if found is None:
            raise AcademyError(f"no bank task {task_id!r}")
        n, task = found
        attempts, crashes = self._solve_task(task, solver, ExamRule(tasks=1, max_attempts=max_attempts))
        if crashes * 2 > len(attempts):
            raise AcademyError("the model was unavailable; nothing was recorded")
        refs = []
        for a in attempts:
            rec = self.ledger.append(
                "task_attempt", "practice",
                inputs={"level": n, "task": task_id, "attempt": a["n"], "of": max_attempts, "seed": seed,
                        "bank_fp": self.bank.fingerprint(n), "ref": ref, "feedback_seen": a["n"] > 1},
                model=model_name,
                result={"all_passed": a["tests"]["all_passed"], "passed": a["tests"]["passed"],
                        "total": a["tests"]["total"], "p_pass": a["p_pass"]},
                evidence={"code": a["code"], "code_sha": a["code_sha"], "tests": a["tests"]["tests"],
                          "run_error": a["tests"]["error"], "diagnosis": a["diagnosis"], "fix": a["fix"],
                          "change": a["change"]},
                limits={"hidden_tests": "generic test numbers and error types only; judged on the host",
                        "practice": "self-learning practice, not an exam"})
            refs.append(rec["id"])
        last = attempts[-1]
        return {"passed": last["tests"]["all_passed"], "attempts": len(attempts), "last_code": last["code"],
                "diagnosis": last["diagnosis"], "fix": last["fix"], "refs": refs, "level": n, "seed": seed}

    def practice_calibration(self, model_name: str, *, since: str = "") -> dict:
        """Brier of p_pass over practice attempts by one model (optionally only since an ISO date)."""
        probs, outcomes = [], []
        for r in self.ledger.records("task_attempt", "practice"):
            if r["model"] != model_name or (since and r["ts"] < since):
                continue
            p = r["result"].get("p_pass")
            probs.append(0.5 if p is None else p)
            outcomes.append(bool(r["result"]["all_passed"]))
        return {"attempts": len(probs), "brier": round(brier(probs, outcomes), 4) if probs else None}

    def analyze(self, exam_id: str) -> dict:
        """After a failed exam: where it failed, how his own diagnoses went, what to practise. Never reveals tests."""
        self._ledger_ok()
        ex = self.ledger.get(exam_id)
        if not ex or ex.get("kind") != "exam_attempt":
            raise AcademyError(f"no exam {exam_id!r}")
        n = ex["inputs"]["level"]
        atts = [self.ledger.get(r) for r in ex.get("refs", [])]
        failed_tasks = [t for t in ex["evidence"]["tasks"] if not t["passed"]]
        by_test, fixed_after_feedback, diag_missing = {}, 0, 0
        for a in atts:
            for i, t in enumerate(a["evidence"]["tests"], 1):
                if not t["ok"]:
                    key = f"{a['inputs']['task']} test_case_{i} ({public_error(t['error'])})"
                    by_test[key] = by_test.get(key, 0) + 1
            if a["inputs"]["attempt"] > 1:
                if a["result"]["all_passed"]:
                    fixed_after_feedback += 1
                if not a["evidence"]["diagnosis"].strip():
                    diag_missing += 1
        res = ex["result"]
        plan = [f"practise: {t['topic'] or t['task']} (failed after {t['attempts']} attempts)" for t in failed_tasks]
        plan += [f"recurring failing test: {name} ×{c}" for name, c in sorted(by_test.items(), key=lambda x: -x[1])[:6]]
        cal = res.get("calibration") or {}
        if cal.get("brier") is not None and cal["brier"] > ex["inputs"]["rule"]["max_brier"]:
            plan.append("calibration: p_pass was far from reality; state lower confidence before you have evidence")
        if diag_missing:
            plan.append(f"{diag_missing} retries came without a diagnosis: name the cause before changing code")
        return self.ledger.append(
            "error_analysis", f"level-{n}", inputs={"exam": exam_id, "level": n}, model="none",
            result={"failed_tasks": len(failed_tasks), "plan": plan},
            evidence={"failing_tests_by_name": by_test, "fixed_after_feedback": fixed_after_feedback,
                      "retries_without_diagnosis": diag_missing},
            limits={"note": "generic test numbers and error types only; no names, inputs or expected values"},
            refs=[exam_id])

    def reverify(self, exam_id: str) -> dict:
        """Re-run every stored attempt's code against the same hidden tests; each result must match."""
        self._ledger_ok()
        ex = self.ledger.get(exam_id)
        if not ex or ex.get("kind") != "exam_attempt":
            raise AcademyError(f"no exam {exam_id!r}")
        if self.runner is None:
            raise AcademyError("re-verification needs the sandbox (set OTHMAN_SANDBOX=1)")
        n = ex["inputs"]["level"]
        if self.bank is None or self.bank.fingerprint(n) != ex["inputs"]["bank_fp"]:
            raise AcademyError("the bank changed since this exam (fingerprint differs); it cannot be re-verified")
        bank = self.bank.load(n, seed=ex["inputs"]["seed"], runner=self.runner)
        by_id = {t["id"]: t for t in bank["tasks"]}
        mismatches = []
        for rid in ex.get("refs", []):
            a = self.ledger.get(rid)
            t = by_id[a["inputs"]["task"]]
            if ev.sha256(a["evidence"]["code"]) != a["evidence"]["code_sha"]:
                mismatches.append({"attempt": rid, "why": "code hash"})
                continue
            again = run_tests(a["evidence"]["code"], t["hidden"], runner=self.runner, tol=float(t.get("tol", 1e-9)))
            if again["all_passed"] != a["result"]["all_passed"] or again["passed"] != a["result"]["passed"]:
                mismatches.append({"attempt": rid, "was": a["result"]["passed"], "now": again["passed"]})
        return self.ledger.append(
            "reverify", f"level-{n}", inputs={"exam": exam_id, "bank_fp": bank["fingerprint"]}, model="none",
            result={"match": not mismatches, "attempts_checked": len(ex.get("refs", []))},
            evidence={"mismatches": mismatches},
            limits={"note": "code that is not deterministic can differ between runs"}, refs=[exam_id])

    def promote(self, n: int) -> dict:
        g = self.gate(n)
        if not g.passed:
            raise AcademyError(f"level {n} gate is closed: " + "; ".join(g.reasons))
        return self.ledger.append(
            "level_passed", f"level-{n}", inputs={"level": n}, model="none", result={"passed": True},
            evidence={"refs": g.refs}, limits={"note": "the gate is re-derived from evidence every time; this record "
                                                       "is a milestone, not the source of truth"}, refs=g.refs)

    def status(self) -> dict:
        ok, bad = self.ledger.verify()
        levels = []
        for lv in CURRICULUM:
            g = self.gate(lv.n)
            ex = self.exams(lv.n)
            last = ex[-1]["result"] if ex else None
            levels.append({"n": lv.n, "title_en": lv.title_en, "title_ar": lv.title_ar, "phase": lv.phase,
                           "available": self.available(lv), "passed": g.passed, "reasons": g.reasons[:6],
                           "exams": len(ex), "last": last})
        return {"ledger_ok": ok, "ledger_bad_at": bad, "current_level": self.current_level(), "levels": levels}


# ====================================================================== wiring

_SOLVER_SYSTEM = (
    "You are Othman, taking a PRACTICAL task of the QANTS Agent Academy. Write Python 3 code, standard library only, "
    "that implements the brief exactly and defines every function named in `entry`. Hidden tests will call those "
    "functions; you cannot see them. If `history` is not empty, your previous attempts failed: you get only the "
    "numbers of the failing test cases and the error type, so reason from the brief, find the cause, then fix.\n"
    "Answer ONLY with one JSON object:\n"
    "{\"diagnosis\": \"attempt 1: 'first attempt'; later: what was wrong and why, from the evidence\",\n"
    " \"fix\": \"what you changed (later attempts)\",\n"
    " \"code\": \"the complete module\",\n"
    " \"p_pass\": <your calibrated probability, 0..1, that ALL hidden tests pass>}\n"
    "Do not claim you ran or tested anything: you cannot run code here.")


def model_solver(model):
    """Wrap a language model as a task solver. Its text is parsed; it is never trusted beyond the JSON fields."""
    if not callable(getattr(model, "complete_json", None)):
        raise AcademyError("this model cannot take the exam (no JSON completion); use a real model, not the stub")

    def solve(task: dict, history: list) -> dict:
        user = json.dumps({"task": task, "history": history}, ensure_ascii=False)
        raw = model.complete_json(_SOLVER_SYSTEM, user, max_tokens=3000, temperature=0)
        try:
            out = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return out if isinstance(out, dict) else {}
    return solve


def model_name(model) -> str:
    from .roles import unwrap
    m = unwrap(model)
    return str(getattr(m, "name", "") or type(m).__name__)


def default_academy(env=None, *, runner=None) -> Academy:
    import os
    from . import sandbox
    env = os.environ if env is None else env
    if runner is None and sandbox.enabled(env):
        runner = sandbox.runner(env)
    return Academy(ev.default_ledger(env), sk.default_store(env), ExamBank(bank_dir(env)), runner=runner)
