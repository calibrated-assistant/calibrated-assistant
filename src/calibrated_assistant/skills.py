"""Skills library, Voyager-style (the owner's brief, item 3).

Every solution that worked (an agent design, a script, an analysis method) is kept as a recipe:
name, problem, steps, code, when it worked. Before any expert task Othman searches the recipes and the best
matches are shown to the model as reusable know-how.

Every recipe has exactly one status, derived (never written by hand) from its current code:
  LEARNED  - no runnable code: written know-how only, never evidence of practical skill
  TESTED   - SHA-256 of the current code == the hash recorded when that code last PASSED in the sandbox
  FAILED   - SHA-256 of the current code == the hash recorded when that code last FAILED in the sandbox
  UNTESTED - code that never ran, or code edited since its last run (an edit voids any earlier result)

A recipe is marked TESTED only by `test_skill()` / `save_tested()`, i.e. only after its exact code ran in the
sandbox (sandbox.py) and exited 0. The proof is the SHA-256 of the code at test time: editing the code later
drops the mark automatically. Writing "tested": true into a file by hand does not count.

Storage: one JSON file per recipe in <data dir>/skills/. A few starter recipes ship with the package
(skills_seed/, never marked tested); a saved recipe with the same name replaces a starter one.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path

from .books import BM25, tokens

log = logging.getLogger(__name__)

LEARNED, UNTESTED, TESTED, FAILED = "LEARNED", "UNTESTED", "TESTED", "FAILED"
STATUSES = (LEARNED, UNTESTED, TESTED, FAILED)
MAX_SKILLS = 500
MAX_FIELD = 6000


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha(code: str) -> str:
    return hashlib.sha256((code or "").encode("utf-8")).hexdigest()


def slug(name: str) -> str:
    s = re.sub(r"[^\w\-]+", "-", (name or "").strip().lower(), flags=re.U).strip("-")
    return s[:60] or "skill"


@dataclass
class Skill:
    name: str
    problem: str
    steps: list[str] = field(default_factory=list)
    code: str = ""
    worked_when: str = ""
    origin: str = "owner"           # owner | task | seed
    created_at: str = ""
    tested_at: str = ""
    tested_code_sha: str = ""
    tags: list[str] = field(default_factory=list)
    failed_at: str = ""
    failed_code_sha: str = ""

    @property
    def id(self) -> str:
        return slug(self.name)

    @property
    def status(self) -> str:
        if not self.code.strip():
            return LEARNED
        sha = _sha(self.code)
        if self.tested_code_sha and self.tested_code_sha == sha:
            return TESTED
        if self.failed_code_sha and self.failed_code_sha == sha:
            return FAILED
        return UNTESTED

    @property
    def tested(self) -> bool:
        return self.status == TESTED

    @property
    def academy_task(self) -> str:
        """A capability skill names its academy task (tag academy:<task id>); only that task can make it TESTED."""
        return next((t.split(":", 1)[1] for t in self.tags if t.startswith("academy:")), "")

    @property
    def code_sha(self) -> str:
        return _sha(self.code)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["id"], d["tested"], d["status"] = self.id, self.tested, self.status
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Skill":
        steps = d.get("steps") or []
        if isinstance(steps, str):
            steps = [s.strip() for s in steps.splitlines() if s.strip()]
        return cls(name=str(d.get("name") or "")[:120], problem=str(d.get("problem") or "")[:MAX_FIELD],
                   steps=[str(s)[:600] for s in steps][:20], code=str(d.get("code") or "")[:MAX_FIELD],
                   worked_when=str(d.get("worked_when") or "")[:300], origin=str(d.get("origin") or "owner"),
                   created_at=str(d.get("created_at") or ""), tested_at=str(d.get("tested_at") or ""),
                   tested_code_sha=str(d.get("tested_code_sha") or ""),
                   tags=[str(t)[:40] for t in (d.get("tags") or [])][:10],
                   failed_at=str(d.get("failed_at") or ""), failed_code_sha=str(d.get("failed_code_sha") or ""))

    def search_text(self) -> str:
        return " ".join([self.name, self.problem, " ".join(self.steps), " ".join(self.tags)])

    def render(self, lang: str = "ar") -> str:
        mark = status_label(self.status, lang)
        out = [f"🧩 {self.name} ({mark})", f"{'المشكلة' if lang == 'ar' else 'Problem'}: {self.problem}"]
        if self.steps:
            out.append("الخطوات:" if lang == "ar" else "Steps:")
            out += [f"{i}. {s}" for i, s in enumerate(self.steps, 1)]
        if self.code.strip():
            out.append(("الكود:" if lang == "ar" else "Code:") + "\n" + self.code.strip()[:1500])
        if self.worked_when:
            out.append(f"{'متى نجحت' if lang == 'ar' else 'Worked'}: {self.worked_when}")
        return "\n".join(out)


class SkillError(ValueError):
    pass


class SkillStore:
    def __init__(self, root: Path | str, *, seeds: bool = True):
        self.root = Path(root)
        self.seeds = seeds

    def _seed_skills(self) -> list[Skill]:
        if not self.seeds:
            return []
        out = []
        try:
            for f in resources.files(__package__).joinpath("skills_seed").iterdir():
                if f.name.endswith(".json"):
                    s = Skill.from_dict(json.loads(f.read_text(encoding="utf-8")))
                    s.origin, s.tested_code_sha, s.tested_at = "seed", "", ""
                    s.failed_code_sha, s.failed_at = "", ""
                    out.append(s)
        except (OSError, ValueError) as e:
            log.info("seed skills unreadable (%s)", type(e).__name__)
        return out

    def _own(self) -> list[Skill]:
        if not self.root.is_dir():
            return []
        out = []
        for p in sorted(self.root.glob("*.json")):
            try:
                out.append(Skill.from_dict(json.loads(p.read_text(encoding="utf-8"))))
            except (OSError, ValueError):
                log.warning("skipping unreadable skill file %s", p.name)
        return out

    def list(self) -> list[Skill]:
        own = self._own()
        names = {s.id for s in own}
        return own + [s for s in self._seed_skills() if s.id not in names]

    def get(self, name: str) -> Skill | None:
        key = slug(name)
        return next((s for s in self.list() if s.id == key or s.name == name), None)

    def save(self, skill: Skill, *, keep_test: bool = False) -> Skill:
        if not skill.name.strip() or not skill.problem.strip():
            raise SkillError("a recipe needs a name and a problem")
        if not keep_test:
            skill.tested_code_sha, skill.tested_at = "", ""     # only the sandbox may mark a recipe tested
            skill.failed_code_sha, skill.failed_at = "", ""
        if not skill.created_at:
            skill.created_at = _now()
        own = self._own()
        if skill.id not in {s.id for s in own} and len(own) >= MAX_SKILLS:
            raise SkillError(f"the skills library is full ({MAX_SKILLS})")
        self.root.mkdir(parents=True, exist_ok=True)
        d = asdict(skill)
        (self.root / f"{skill.id}.json").write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        return skill

    def delete(self, name: str) -> bool:
        p = self.root / f"{slug(name)}.json"
        if p.is_file():
            p.unlink()
            return True
        return False

    def search(self, query: str, k: int = 3) -> list[tuple[Skill, float]]:
        items = self.list()
        q = tokens(query)
        if not items or not q:
            return []
        scores = BM25([tokens(s.search_text()) for s in items]).scores(q)
        scores = self._add_semantic(query, items, scores)
        ranked = sorted(zip(items, scores), key=lambda x: -x[1])
        return [(s, round(sc, 3)) for s, sc in ranked if sc > 0][:k]


    def _add_semantic(self, query: str, items: list[Skill], scores: list[float]) -> list[float]:
        """Hybrid: with OTHMAN_SEMANTIC=1 a recipe the vectors find gets a bonus on top of its keyword score."""
        try:
            from . import semantic
            idx = semantic.shared_index()
            if idx is None:
                return scores
            semantic.ensure_synced(idx, skills=self)
            found = idx.search(query, k=5, kinds=("skill",))
        except Exception as e:
            log.info("semantic skill search skipped (%s)", type(e).__name__)
            return scores
        pos = {s.id: i for i, s in enumerate(items)}
        top, top_cos = max(scores, default=0.0), max((v.cosine for v in found), default=0.0)
        out = list(scores)
        for v in found:
            if v.ref in pos:
                out[pos[v.ref]] += semantic.bonus(v.cosine, idx.model, top, top_cos)
        return out


def default_store(env=None) -> SkillStore:
    from .paths import app_data_dir
    return SkillStore(app_data_dir(env) / "skills")


SELF_LEARNED_TAGS = ("learned", "radar", "reflection")
OWNER_OK = "owner-ok:"


def is_self_learned(skill: "Skill") -> bool:
    """Made by Othman himself (self-learning, radar, reflection), not written by the owner."""
    return any(t in SELF_LEARNED_TAGS for t in skill.tags)


def owner_approved(skill: "Skill") -> bool:
    """The owner approved exactly the current code (the tag carries its hash; any edit voids the approval)."""
    return (OWNER_OK + skill.code_sha[:12]) in skill.tags


def approve(store: "SkillStore", name: str) -> "Skill":
    """The owner's explicit OK for a self-learned skill that already passed its practice task (TESTED)."""
    s = store.get(name)
    if s is None:
        raise SkillError(f"no recipe named {name!r}")
    if not is_self_learned(s):
        raise SkillError("only self-learned skills need the owner's OK")
    if s.status != TESTED:
        raise SkillError("only a TESTED skill can be approved: it must pass its hidden-test practice task first")
    s.tags = [t for t in s.tags if not t.startswith(OWNER_OK)][:9] + [OWNER_OK + s.code_sha[:12]]
    return store.save(s, keep_test=True)


def revoke(store: "SkillStore", name: str) -> "Skill":
    s = store.get(name)
    if s is None:
        raise SkillError(f"no recipe named {name!r}")
    s.tags = [t for t in s.tags if not t.startswith(OWNER_OK)]
    return store.save(s, keep_test=True)


def usable(skill: "Skill") -> bool:
    """May this skill be shown to the model in an answer? TESTED, and for self-learned skills the owner's OK too."""
    return skill.status == TESTED and (not is_self_learned(skill) or owner_approved(skill))


def context_for(store: SkillStore, topic: str, k: int = 3) -> str:
    """The block shown to the model before an expert task ("" when nothing matches).
    Only TESTED skills: an UNTESTED, LEARNED or FAILED skill is never used in an answer (self-learning rule)."""
    found = [(s, sc) for s, sc in store.search(topic, k=k * 4) if usable(s)][:k]
    if not found:
        return ""
    lines = ["SAVED SKILLS (TESTED only: each one passed hidden tests or a sandbox run; reuse them when they fit. "
             "Skills that are not tested are never shown here, and must never be presented as known):"]
    for s, _ in found:
        steps = "; ".join(s.steps[:6])
        lines.append(f"- {s.name} [{'tested' if s.tested else 'untested'}]: {s.problem[:300]}"
                     + (f" Steps: {steps[:600]}" if steps else ""))
    return "\n".join(lines)


def save_tested(store: SkillStore, skill: Skill, result) -> Skill:
    """Save `skill` marked tested, given a sandbox RunResult for exactly this code. Refuses a failed run."""
    if result is None or not getattr(result, "ok", False):
        raise SkillError("the code did not run successfully in the sandbox, so the recipe cannot be marked tested")
    if (getattr(result, "code_sha", None) or None) not in (None, _sha(skill.code)):
        raise SkillError("the sandbox ran different code")
    skill.tested_code_sha, skill.tested_at = _sha(skill.code), _now()
    skill.failed_code_sha, skill.failed_at = "", ""
    if not skill.worked_when:
        skill.worked_when = f"ran in the sandbox {skill.tested_at}"
    return store.save(skill, keep_test=True)


def save_failed(store: SkillStore, skill: Skill, result) -> Skill:
    """Record that exactly this code FAILED in the sandbox (clears any earlier pass)."""
    if (getattr(result, "code_sha", None) or None) not in (None, _sha(skill.code)):
        raise SkillError("the sandbox ran different code")
    skill.failed_code_sha, skill.failed_at = _sha(skill.code), _now()
    skill.tested_code_sha, skill.tested_at = "", ""
    return store.save(skill, keep_test=True)


def status_label(status: str, lang: str = "ar") -> str:
    ar = {LEARNED: "📘 معرفة فقط (LEARNED)", UNTESTED: "🧪 مش مجرَّبة (UNTESTED)",
          TESTED: "✅ مجرَّبة بالصندوق (TESTED)", FAILED: "❌ فشلت بالصندوق (FAILED)"}
    en = {LEARNED: "📘 knowledge only (LEARNED)", UNTESTED: "🧪 not tested (UNTESTED)",
          TESTED: "✅ tested in the sandbox (TESTED)", FAILED: "❌ failed in the sandbox (FAILED)"}
    return (ar if lang == "ar" else en).get(status, status)


def _result_digest(result) -> dict:
    g = lambda k, d=None: getattr(result, k, d)
    out, err = str(g("stdout", "") or ""), str(g("stderr", "") or "")
    return {"ok": bool(g("ok", False)), "exit_code": g("exit_code"), "timed_out": bool(g("timed_out", False)),
            "seconds": round(float(g("seconds", 0) or 0), 2), "error": str(g("error", "") or ""),
            "stdout_sha": hashlib.sha256(out.encode()).hexdigest(), "stdout_tail": out[-1500:],
            "stderr_tail": err[-1500:]}


def test_skill(store: SkillStore, name: str, *, runner=None, env=None, ledger=None, model: str = "none"):
    """Run a recipe's code in the sandbox; TESTED when it succeeds, FAILED when it does not. Returns (skill, result).

    With `ledger` (evidence.Ledger) every run, pass or fail, is written as a `skill_test` record with the six
    required fields (ACADEMY_SPEC 3.1, condition 3)."""
    from . import sandbox
    s = store.get(name)
    if s is None:
        raise SkillError(f"no recipe named {name!r}")
    if not s.code.strip():
        raise SkillError("this recipe has no code to run")
    if is_self_learned(s):
        raise SkillError(f"«{s.name}» was learned by Othman himself: it becomes TESTED only by passing a practice "
                         "task with hidden tests, never by running its own code")
    if s.academy_task:
        raise SkillError(f"«{s.name}» is a capability skill: it becomes TESTED only when its academy task "
                         f"({s.academy_task}) passes hidden tests, not by running its own code")
    run = runner or (lambda code: sandbox.run_python(code, env=env))
    result = run(s.code)
    s.origin = "owner" if s.origin == "seed" else s.origin
    if getattr(result, "ok", False):
        s = save_tested(store, s, result)
    else:
        s = save_failed(store, s, result)
    if ledger is not None:
        ledger.append("skill_test", f"skill:{s.id}",
                      inputs={"skill": s.id, "code_sha": _sha(s.code), "code": s.code, "has_assert": "assert" in s.code},
                      model=model or "none",
                      result={"passed": bool(getattr(result, "ok", False)), "status": s.status},
                      evidence=_result_digest(result),
                      limits={"sandbox": getattr(result, "limits", None) or {},
                              "profile": getattr(result, "profile", "stdlib"),
                              "note": "exit 0 only proves the code ran; the asserts inside it are the actual check"})
    return s, result


def candidate_from_answer(question: str, answer: str, key_points: list[str], confidence: float | None,
                          kind: str) -> Skill:
    """A recipe draft from a successful expert task (never tested; code is whatever code block the answer had)."""
    m = re.search(r"```(?:python|py)?\s*\n(.*?)```", answer or "", re.S)
    when = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return Skill(name=(question or "recipe").strip().splitlines()[0][:80], problem=(question or "").strip()[:1000],
                 steps=[p for p in key_points if p][:8] or [(answer or "").strip()[:500]],
                 code=(m.group(1).strip() if m else ""), origin="task",
                 worked_when=f"{kind} task {when}" + (f", confidence {round(100 * confidence)}%" if confidence else ""),
                 tags=[kind])
