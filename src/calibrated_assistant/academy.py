"""QANTS Agent Academy - the Learning Engine (docs/ACADEMY_SPEC.md, section 5). Phase 1.

The academy does not "teach" by storing text. It runs a loop and only believes evidence:

    study -> build skill code -> skill_test in the sandbox -> (FAILED -> fix -> test again)
          -> exam from a HIDDEN bank, graded by deterministic code -> failed -> error analysis -> fix -> retry
          -> passed -> gate -> next level

Rules enforced here (each has a test in tests/test_academy.py):
  * The level is DERIVED from the evidence ledger every time; it is never stored as a number anyone can edit.
  * An exam for level n is refused until the gate of level n-1 passes.
  * After a failed attempt the next attempt is refused until an error analysis of it exists.
  * Only `public_item()` reaches the model. Answer keys and hidden test inputs never leave this module.
  * Grading is plain code on the host. For code items the candidate's function runs in the sandbox on the hidden
    inputs and prints its outputs; the comparison with the expected values happens OUTSIDE the sandbox.
  * Answers are committed (hashed into the ledger) before grading. Any attempt can be re-graded (`reverify`).
  * A model's claim ("I passed", "I tested it") is never read as evidence anywhere.
  * This module never talks to Mizan.
"""
from __future__ import annotations

import json
import keyword
import logging
import math
import random
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from . import evidence as ev
from . import skills as sk
from .scoring import brier

log = logging.getLogger(__name__)

TYPES = ("mcq", "numeric", "tf", "code_io")
PHASE1_CAPS = frozenset({"sandbox"})
CURRENT_PHASE = 1                     # raise only with the phase's own spec section, code and tests


class AcademyError(RuntimeError):
    pass


# ====================================================================== curriculum

@dataclass(frozen=True)
class ExamRule:
    quota: dict                       # items per type in one exam form
    pass_score: float = 0.80          # share of items answered correctly
    max_brier: float = 0.20           # on the tf items (calibration)
    min_code_score: float = 0.80      # share of code items with every hidden case right

    @property
    def size(self) -> int:
        return sum(self.quota.values())


@dataclass(frozen=True)
class Level:
    n: int
    key: str
    title_en: str
    title_ar: str
    phase: int
    needs: tuple
    objectives: tuple
    skills: tuple                     # recipes that must be TESTED, contain an assert, and have a ledger record
    exam: ExamRule | None = None
    projects: tuple = ()              # phase 2+: build reports required (builder.py)

    @property
    def subject(self) -> str:
        return f"level-{self.n}"


_STD_EXAM = ExamRule(quota={"mcq": 8, "numeric": 3, "tf": 6, "code_io": 3})

CURRICULUM: tuple[Level, ...] = (
    Level(1, "foundations", "AI Foundations", "الأساسيات", 1, ("sandbox",),
          ("LLMs and Transformers", "tokens and context windows", "embeddings and similarity", "RAG", "memory"),
          ("cosine-similarity", "text-chunking", "top-k-retrieval"), _STD_EXAM),
    Level(2, "architecture", "Agent Architecture", "بنية الوكلاء", 1, ("sandbox",),
          ("the agent loop", "planning", "memory", "reasoning and decisions", "state management"),
          ("agent-loop-state-machine", "tool-call-validator", "memory-buffer"), _STD_EXAM),
    Level(3, "engineering", "Agent Engineering", "هندسة الوكلاء", 2, ("sandbox", "agent_sandbox", "builder"),
          ("Python", "LangGraph", "LangChain", "APIs", "MCP", "tool calling", "sandboxing"),
          (), _STD_EXAM, projects=("agent-1",)),
    Level(4, "multi_agent", "Multi-Agent Engineering", "أنظمة متعددة الوكلاء", 2,
          ("sandbox", "agent_sandbox", "builder"),
          ("teams of agents", "task routing", "coordination", "conflict resolution", "supervision"),
          (), _STD_EXAM, projects=("agent-2", "agent-3", "multi-agent-1")),
    Level(5, "evaluation", "Agent Evaluation", "تقييم الوكلاء", 2, ("sandbox",),
          ("accuracy", "Brier", "ECE", "latency", "cost", "reliability"),
          ("brier-ece-report", "latency-cost-report"), _STD_EXAM),
    Level(6, "security", "Agent Security", "أمن الوكلاء", 2, ("sandbox", "agent_sandbox"),
          ("prompt injection", "data leakage", "tool permissions", "execution isolation", "audit logs"),
          ("tool-permission-policy", "secret-scrubber"), _STD_EXAM),
    Level(7, "learning", "Agent Learning", "تعلّم الوكلاء", 2, ("sandbox",),
          ("learning from feedback", "skill improvement", "error analysis", "testing new versions"),
          ("error-clustering", "version-ab-compare"), _STD_EXAM),
    Level(8, "professional", "Professional Agent Architect", "مهندس وكلاء محترف", 3,
          ("sandbox", "agent_sandbox", "builder", "certify"),
          ("capstone: design, build, test and document an autonomous agent; defend it before an automated panel",),
          (), _STD_EXAM, projects=("capstone",)),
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
    """The exam bank folder. Refused when it sits inside (or contains) any folder Othman reads or writes."""
    import os
    from .paths import app_data_dir, books_dir, sources_dir
    env = os.environ if env is None else env
    d = Path(env.get("OTHMAN_ACADEMY_BANK") or (Path.home() / "QANTS-Academy" / "bank")).expanduser()
    for name, other in (("data", app_data_dir(env)), ("sources", sources_dir(env)), ("books", books_dir(env))):
        if _inside(d, other) or _inside(other, d):
            raise AcademyError(f"the exam bank must stay outside Othman's {name} folder ({other}); move it")
    return d


def _check_item(it: dict) -> None:
    iid = it.get("id")
    if not iid or it.get("type") not in TYPES or not str(it.get("prompt") or "").strip():
        raise AcademyError(f"bank item {iid!r}: needs id, a type in {TYPES} and a prompt")
    t, a = it["type"], it.get("answer")
    if t == "mcq" and (not isinstance(it.get("choices"), dict) or a not in it["choices"]):
        raise AcademyError(f"bank item {iid}: mcq needs choices and an answer key among them")
    if t == "numeric" and (isinstance(a, bool) or not isinstance(a, (int, float))):
        raise AcademyError(f"bank item {iid}: numeric needs a number answer")
    if t == "tf" and not isinstance(a, bool):
        raise AcademyError(f"bank item {iid}: tf needs a true/false answer")
    if t == "code_io":
        fn = it.get("function") or ""
        if not fn.isidentifier() or keyword.iskeyword(fn):
            raise AcademyError(f"bank item {iid}: code_io needs a valid function name")
        cases = it.get("cases")
        if not isinstance(cases, list) or not cases or not all(isinstance(c, dict) and isinstance(c.get("args"), list)
                                                               and "expect" in c for c in cases):
            raise AcademyError(f"bank item {iid}: code_io needs cases with args (a list) and expect")


class ExamBank:
    def __init__(self, root: Path | str):
        self.root = Path(root)

    def path(self, n: int) -> Path:
        return self.root / f"level-{n}.json"

    def fingerprint(self, n: int) -> str | None:
        p = self.path(n)
        return ev.sha256(p.read_bytes()) if p.is_file() else None

    def load(self, n: int) -> dict:
        p = self.path(n)
        if not p.is_file():
            raise AcademyError(f"no exam bank for level {n} (expected {p.name} in the bank folder)")
        try:
            bank = json.loads(p.read_text(encoding="utf-8"))
        except ValueError as e:
            raise AcademyError(f"the level {n} bank is not valid JSON ({e})") from e
        items = bank.get("items") or []
        seen = set()
        for it in items:
            _check_item(it)
            if it["id"] in seen:
                raise AcademyError(f"duplicate bank item id {it['id']}")
            seen.add(it["id"])
        bank["items"], bank["fingerprint"] = items, ev.sha256(p.read_bytes())
        return bank


def public_item(it: dict) -> dict:
    """The ONLY view of an item the answerer ever gets: no answer key, no hidden cases, no tolerance."""
    out = {"id": it["id"], "type": it["type"], "topic": it.get("topic", ""), "prompt": it["prompt"]}
    if it["type"] == "mcq":
        out["choices"] = dict(it["choices"])
    if it["type"] == "code_io":
        out["function"] = it["function"]
        if it.get("signature"):
            out["signature"] = it["signature"]
    return out


# ====================================================================== deterministic grading

_HARNESS = '''

import json as _qj
_q_cases = _qj.loads({cases!r})
_q_out = []
for _q_args in _q_cases:
    try:
        _q_v = {fn}(*_q_args)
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
        if math.isnan(float(got)):
            return False
        return abs(float(got) - float(want)) <= tol
    if isinstance(want, list) and isinstance(got, list):
        return len(got) == len(want) and all(_same(g, w, tol) for g, w in zip(got, want))
    if isinstance(want, dict) and isinstance(got, dict):
        return set(got) == set(want) and all(_same(got[k], want[k], tol) for k in want)
    return got == want


def _p_true(ans: dict) -> float | None:
    try:
        p = float(ans.get("p_true"))
    except (TypeError, ValueError, AttributeError):
        return None
    return None if math.isnan(p) else min(1.0, max(0.0, p))


def grade_item(it: dict, ans, *, runner=None) -> dict:
    """Grade one answer. Returns {correct, error, ...}; never includes the key or the hidden inputs."""
    ans = ans if isinstance(ans, dict) else {}
    t = it["type"]
    if t == "mcq":
        c = str(ans.get("choice") or "").strip().upper()[:1]
        if not c:
            return {"correct": False, "error": "no_answer"}
        return {"correct": c == str(it["answer"]).upper(), "error": "" if c == str(it["answer"]).upper() else "wrong"}
    if t == "numeric":
        try:
            v = float(ans.get("value"))
        except (TypeError, ValueError):
            return {"correct": False, "error": "format"}
        ok = not math.isnan(v) and abs(v - float(it["answer"])) <= float(it.get("tol", 0) or 0)
        return {"correct": ok, "error": "" if ok else "wrong"}
    if t == "tf":
        p = _p_true(ans)
        if p is None:
            return {"correct": False, "error": "format", "p_true": 0.5}
        ok = (p > 0.5) == bool(it["answer"]) and p != 0.5
        return {"correct": ok, "error": "" if ok else "wrong", "p_true": p}
    # code_io
    code = str(ans.get("code") or "")
    total = len(it["cases"])
    if not code.strip():
        return {"correct": False, "error": "no_answer", "cases_passed": 0, "cases_total": total}
    if runner is None:
        raise AcademyError("code items need the sandbox (set OTHMAN_SANDBOX=1)")
    marker = "@@QANTS-" + secrets.token_hex(8) + "@@"
    prog = code + _HARNESS.format(cases=json.dumps([c["args"] for c in it["cases"]]), fn=it["function"], marker=marker)
    r = runner(prog)
    line = next((ln for ln in reversed(str(getattr(r, "stdout", "") or "").splitlines()) if ln.startswith(marker)), None)
    base = {"cases_total": total, "exit_code": getattr(r, "exit_code", None),
            "stderr_tail": str(getattr(r, "stderr", "") or "")[-600:]}
    if getattr(r, "timed_out", False):
        return {"correct": False, "error": "timeout", "cases_passed": 0, **base}
    if line is None:
        return {"correct": False, "error": "crash", "cases_passed": 0, **base}
    try:
        outs = json.loads(line[len(marker):])
    except ValueError:
        return {"correct": False, "error": "crash", "cases_passed": 0, **base}
    tol = float(it.get("tol", 1e-9) or 0)
    passed = sum(1 for o, c in zip(outs, it["cases"]) if isinstance(o, list) and len(o) == 2 and o[0] == "ok"
                 and _same(o[1], c["expect"], tol))
    raised = sum(1 for o in outs if isinstance(o, list) and o and o[0] == "err")
    ok = passed == total and len(outs) == total
    return {"correct": ok, "error": "" if ok else ("crash" if raised and not passed else "wrong"),
            "cases_passed": passed, **base}


def _score(items: list[dict], graded: dict[str, dict], rule: ExamRule) -> dict:
    n = len(items)
    correct = sum(1 for it in items if graded[it["id"]]["correct"])
    tf = [it for it in items if it["type"] == "tf"]
    b = round(brier([graded[it["id"]].get("p_true", 0.5) for it in tf], [bool(it["answer"]) for it in tf]), 4) if tf else 0.0
    code = [it for it in items if it["type"] == "code_io"]
    code_score = (sum(1 for it in code if graded[it["id"]]["correct"]) / len(code)) if code else 1.0
    by_type = {}
    for t in TYPES:
        its = [it for it in items if it["type"] == t]
        if its:
            by_type[t] = f"{sum(1 for it in its if graded[it['id']]['correct'])}/{len(its)}"
    score = round(correct / n, 4) if n else 0.0
    passed = score >= rule.pass_score and b <= rule.max_brier and code_score >= rule.min_code_score
    return {"passed": passed, "score": score, "brier": b, "code_score": round(code_score, 4), "n": n,
            "correct": correct, "by_type": by_type,
            "rule": {"pass_score": rule.pass_score, "max_brier": rule.max_brier, "min_code_score": rule.min_code_score}}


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

    def _attempts(self, n: int) -> list[dict]:
        return self.ledger.records("exam_attempt", f"level-{n}")

    def _skill_evidence(self, name: str) -> tuple[bool, str, str | None]:
        s = self.skills.get(name)
        if s is None:
            return False, f"skill «{name}» does not exist yet", None
        if s.status != sk.TESTED:
            return False, f"skill «{name}» is {s.status}, not TESTED", None
        if "assert" not in s.code:
            return False, f"skill «{name}» has no assert: running without a check proves nothing", None
        rec = next((r for r in reversed(self.ledger.records("skill_test", f"skill:{s.id}"))
                    if r["inputs"].get("code_sha") == s.code_sha and r["result"].get("passed")), None)
        if rec is None:
            return False, f"skill «{name}»: no passing skill_test record for its current code in the ledger", None
        return True, "", rec["id"]

    # ------------------------------------------------------------ gates (condition 1)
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
            g.reasons.append(f"the level {n} exam bank is not available, so the exam evidence cannot be checked")
        else:
            ex = next((r for r in reversed(self._attempts(n)) if r["result"].get("passed")
                       and r["inputs"].get("bank_fp") == fp), None)
            if ex is None:
                g.reasons.append(f"no passed exam for level {n} on the current bank")
            else:
                g.refs.append(ex["id"])
        for name in lv.skills:
            good, why, rid = self._skill_evidence(name)
            if good:
                g.refs.append(rid)
            else:
                g.reasons.append(why)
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

    # ------------------------------------------------------------ learning loop
    def record_study(self, n: int, topic: str, sources=()) -> dict:
        level(n)
        if not str(topic).strip():
            raise AcademyError("a study record needs a topic")
        return self.ledger.append(
            "study", f"level-{n}", inputs={"level": n, "topic": str(topic)[:200]}, model="none",
            result={"recorded": True}, evidence={"sources": [str(s)[:120] for s in sources]},
            limits={"note": "a study record is not evidence of skill; only skill tests and exams count"})

    def skill_test(self, name: str, *, model: str = "none"):
        self._ledger_ok()
        if self.runner is None:
            raise AcademyError("the sandbox is off (set OTHMAN_SANDBOX=1)")
        return sk.test_skill(self.skills, name, runner=self.runner, ledger=self.ledger, model=model)

    def _form(self, bank: dict, rule: ExamRule, seed: int, avoid: set) -> list[dict]:
        rng = random.Random(seed)
        form = []
        for t, k in rule.quota.items():
            pool = [it for it in bank["items"] if it["type"] == t]
            if len(pool) < k:
                raise AcademyError(f"the bank has {len(pool)} {t} items, the exam needs {k}")
            fresh = [it for it in pool if it["id"] not in avoid]
            used = [it for it in pool if it["id"] in avoid]
            rng.shuffle(fresh)
            rng.shuffle(used)
            form += (fresh + used)[:k]
        rng.shuffle(form)
        return form

    def take_exam(self, n: int, answerer, *, model_name: str, seed: int | None = None) -> dict:
        lv = level(n)
        self._ledger_ok()
        if not self.available(lv):
            raise AcademyError(f"level {n} is not available yet: {self._why_unavailable(lv)}")
        if lv.exam is None:
            raise AcademyError(f"level {n} has no written exam")
        if n > 1:
            prev = self.gate(n - 1)
            if not prev.passed:
                raise AcademyError(f"level {n - 1} is not passed: " + "; ".join(prev.reasons))
        attempts = self._attempts(n)
        if attempts and not attempts[-1]["result"].get("passed"):
            last = attempts[-1]["id"]
            if not any(last in r.get("refs", []) for r in self.ledger.records("error_analysis", f"level-{n}")):
                raise AcademyError(f"the last attempt ({last}) failed; analyse it first (academy analyze {last})")
        if self.bank is None:
            raise AcademyError("no exam bank folder")
        bank = self.bank.load(n)
        seed = secrets.randbelow(2 ** 31) if seed is None else int(seed)
        avoid = set(attempts[-1]["inputs"].get("item_ids", [])) if attempts else set()
        form = self._form(bank, lv.exam, seed, avoid)
        if any(it["type"] == "code_io" for it in form) and self.runner is None:
            raise AcademyError("this exam has code items and the sandbox is off (set OTHMAN_SANDBOX=1)")

        # 1) answers: the answerer only ever sees public_item()
        answers, crashed = {}, 0
        for it in form:
            try:
                a = answerer(public_item(it))
            except Exception as e:                      # one answerer crash is a wrong answer, not an exam crash
                log.info("answerer failed on %s (%s)", it["id"], type(e).__name__)
                a, crashed = {}, crashed + 1
            answers[it["id"]] = a if isinstance(a, dict) else {}
        if crashed * 2 > len(form):                     # the model is down: an outage is not a competence result
            raise AcademyError(f"the answerer failed on {crashed}/{len(form)} items (model unavailable?); "
                               "nothing was recorded, try again later")
        # 2) commit before any grading
        commit = ev.sha256(ev.canonical(answers))
        c = self.ledger.append(
            "exam_commit", lv.subject,
            inputs={"level": n, "bank_id": bank.get("bank_id"), "bank_fp": bank["fingerprint"],
                    "item_ids": [it["id"] for it in form], "seed": seed},
            model=model_name, result={"answers_sha256": commit}, evidence={"answers_sha256": commit},
            limits={"note": "written before grading; the attempt record must reproduce this hash"})
        # 3) deterministic grading on the host
        graded = {it["id"]: grade_item(it, answers[it["id"]], runner=self.runner) for it in form}
        result = _score(form, graded, lv.exam)
        sandbox_limits = {}
        if self.runner is not None and any(it["type"] == "code_io" for it in form):
            sandbox_limits = {"timeout_s": 60, "memory_mb": 512, "network": "blocked", "env": "empty"}
        per_item = [{"id": it["id"], "type": it["type"], "topic": it.get("topic", ""),
                     **{k: v for k, v in graded[it["id"]].items()}} for it in form]
        rec = self.ledger.append(
            "exam_attempt", lv.subject,
            inputs={"level": n, "bank_id": bank.get("bank_id"), "bank_version": bank.get("version"),
                    "bank_fp": bank["fingerprint"], "item_ids": [it["id"] for it in form], "seed": seed,
                    "attempt_no": len(attempts) + 1, "commit_ref": c["id"]},
            model=model_name, result=result,
            evidence={"answers": answers, "answers_sha256": commit, "items": per_item},
            limits={"grader": "deterministic code on the host; no language model grades anything",
                    "answers": "produced by the model under test; they are inputs to grading, never evidence",
                    "sandbox": sandbox_limits, "form_size": lv.exam.size,
                    "not_covered": "design judgement and open answers (phase 3 panel)"},
            refs=[c["id"]])
        return rec

    def analyze(self, attempt_id: str) -> dict:
        """Error analysis of one attempt: where and how it failed, what to study and rebuild. Never reveals keys."""
        self._ledger_ok()
        att = self.ledger.get(attempt_id)
        if not att or att.get("kind") != "exam_attempt":
            raise AcademyError(f"no exam attempt {attempt_id!r}")
        n = att["inputs"]["level"]
        lv = level(n)
        wrong = [i for i in att["evidence"]["items"] if not i["correct"]]
        by_topic, by_error = {}, {}
        for i in wrong:
            by_topic[i["topic"] or i["type"]] = by_topic.get(i["topic"] or i["type"], 0) + 1
            by_error[i["error"] or "wrong"] = by_error.get(i["error"] or "wrong", 0) + 1
        crashes = [{"id": i["id"], "stderr_tail": i.get("stderr_tail", "")[-300:]} for i in wrong
                   if i["type"] == "code_io" and i.get("error") in ("crash", "timeout")]
        skills_todo = [name for name in lv.skills if not self._skill_evidence(name)[0]]
        res = att["result"]
        failed_rules = [r for r, bad in (("score", res["score"] < res["rule"]["pass_score"]),
                                         ("calibration (brier)", res["brier"] > res["rule"]["max_brier"]),
                                         ("code", res["code_score"] < res["rule"]["min_code_score"])) if bad]
        plan = [f"study again: {t}" for t, _ in sorted(by_topic.items(), key=lambda x: -x[1])]
        if by_error.get("format"):
            plan.append("answer format: return exactly the JSON asked for")
        if res["brier"] > res["rule"]["max_brier"]:
            plan.append("calibration: lower the confidence where you are unsure; 0.5 is never a correct tf answer")
        plan += [f"build or fix skill «{s}» and run academy skill-test on it" for s in skills_todo]
        return self.ledger.append(
            "error_analysis", lv.subject, inputs={"attempt": attempt_id, "level": n}, model="none",
            result={"wrong": len(wrong), "failed_rules": failed_rules, "plan": plan},
            evidence={"by_topic": by_topic, "by_error": by_error, "code_errors": crashes,
                      "skills_without_evidence": skills_todo},
            limits={"note": "no answer keys and no hidden inputs are shown; the plan points at topics, not questions"},
            refs=[attempt_id])

    def reverify(self, attempt_id: str) -> dict:
        """Re-grade a stored attempt against the bank (same fingerprint required); the result must match."""
        self._ledger_ok()
        att = self.ledger.get(attempt_id)
        if not att or att.get("kind") != "exam_attempt":
            raise AcademyError(f"no exam attempt {attempt_id!r}")
        n = att["inputs"]["level"]
        bank = self.bank.load(n) if self.bank else None
        if bank is None or bank["fingerprint"] != att["inputs"]["bank_fp"]:
            raise AcademyError("the bank changed since this attempt (fingerprint differs); it cannot be re-graded")
        answers = att["evidence"]["answers"]
        commit_ok = ev.sha256(ev.canonical(answers)) == att["evidence"]["answers_sha256"]
        commit_rec = self.ledger.get(att["inputs"].get("commit_ref", ""))
        commit_ok = commit_ok and bool(commit_rec) and \
            commit_rec["result"].get("answers_sha256") == att["evidence"]["answers_sha256"]
        by_id = {it["id"]: it for it in bank["items"]}
        form = [by_id[i] for i in att["inputs"]["item_ids"]]
        graded = {it["id"]: grade_item(it, answers.get(it["id"], {}), runner=self.runner) for it in form}
        again = _score(form, graded, level(n).exam)
        keys = ("passed", "score", "brier", "code_score", "correct")
        match = commit_ok and all(again[k] == att["result"][k] for k in keys)
        return self.ledger.append(
            "reverify", f"level-{n}", inputs={"attempt": attempt_id, "bank_fp": bank["fingerprint"]}, model="none",
            result={"match": match, "commit_ok": commit_ok, **{k: again[k] for k in keys}},
            evidence={"original": {k: att["result"][k] for k in keys}},
            limits={"note": "code items run again in the sandbox; a candidate function that is not deterministic "
                            "can differ"},
            refs=[attempt_id])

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
            att = self._attempts(lv.n)
            levels.append({"n": lv.n, "title_en": lv.title_en, "title_ar": lv.title_ar, "phase": lv.phase,
                           "available": self.available(lv), "passed": g.passed, "reasons": g.reasons[:6],
                           "attempts": len(att), "last_score": att[-1]["result"].get("score") if att else None})
        return {"ledger_ok": ok, "ledger_bad_at": bad, "current_level": self.current_level(), "levels": levels}


# ====================================================================== wiring

_EXAM_SYSTEM = (
    "You are taking a written exam of the QANTS Agent Academy. Answer ONLY with one JSON object, nothing else.\n"
    "mcq -> {\"choice\": \"<letter>\"}\n"
    "numeric -> {\"value\": <number>}\n"
    "tf -> {\"p_true\": <your probability that the statement is TRUE, 0..1>}  (calibrated: never exactly 0.5)\n"
    "code_io -> {\"code\": \"<complete Python (standard library only) defining the named function>\"}\n"
    "No explanations outside the JSON. Do not claim you ran or tested anything.")


def model_answerer(model):
    """Wrap a language model as an exam answerer. Its text is parsed; it is never trusted beyond the JSON fields."""
    if not callable(getattr(model, "complete_json", None)):
        raise AcademyError("this model cannot take the exam (no JSON completion); use a real model, not the stub")

    def answer(item: dict) -> dict:
        user = json.dumps(item, ensure_ascii=False)
        raw = model.complete_json(_EXAM_SYSTEM, user, max_tokens=1500 if item["type"] == "code_io" else 300,
                                  temperature=0)
        try:
            out = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return out if isinstance(out, dict) else {}
    return answer


def model_name(model) -> str:
    from .roles import unwrap
    m = unwrap(model)
    return str(getattr(m, "name", "") or type(m).__name__)


def default_academy(env=None, *, runner=None) -> Academy:
    import os
    from . import sandbox
    env = os.environ if env is None else env
    if runner is None and sandbox.enabled(env):
        runner = lambda code: sandbox.run_python(code, env=env)
    try:
        bank = ExamBank(bank_dir(env))
    except AcademyError:
        raise
    return Academy(ev.default_ledger(env), sk.default_store(env), bank, runner=runner)
