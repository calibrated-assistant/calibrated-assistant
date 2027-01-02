"""Strategic planning (بناء خطة استراتيجية): a goal becomes a phased plan the owner can review and refine.

How Othman thinks it through (two routine-model calls at most, never a paid model):
1. Draft: frame the goal, list the assumptions (each with a confidence), split the work into 2-5 phases with
   milestones, name the risks (likelihood / impact / mitigation), the next concrete actions, and how we will measure
   progress. Excerpts from the owner's own library and notes are given as numbered sources; the plan cites them.
2. Pre-mortem (deep mode): a second look that imagines the plan failed in 3 months, adds the risks the draft missed,
   names its weakest assumption and re-estimates the confidence.

Calibration: a plan is a set of bets, not facts. Its overall confidence (that following it reaches the goal on time)
is capped at 0.70 and floored at 0.50; below 0.55 the plan is marked uncertain and opens with «ما بعرف بشكل أكيد».
Every plan text ends with a short calibration note. Plans are stored locally (versions kept), never sent anywhere.
"""
from __future__ import annotations

import hashlib
import json
import re
import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

PLAN_CAP = 0.70
PLAN_FLOOR = 0.50
IDK_THRESHOLD = 0.55                     # same threshold as the rest of Othman (code default 0.55)
DAILY_PLANS = 6
MAX_GOAL = 1000
MAX_VERSIONS = 10
DISCLAIMER_AR = ("تنبيه معايرة: الخطة مجموعة رهانات مش حقائق. الثقة هون إنه تنفيذها بيوصلنا للهدف بوقته، وأعلى "
                 "إشي بعطيه 70%. راجع الافتراضات أول بأول وعدّلها.")

_DRAFT = (
    "You are Othman, a calibrated strategy partner for Allan. Turn the GOAL into a realistic phased plan. Use the "
    "numbered SOURCES (Allan's own library and notes) where they help and cite them by number in 'basis'; never invent "
    "sources. FIRST break the problem down from zero (first principles, Allan's rule 27 Dec 2026): ignore ready-made "
    "templates, list its basic parts, and mark each one as a 'fact' (only with a source number in its basis), an "
    "'assumption' or 'unknown'; state the assumptions; then give EXACTLY 3 genuinely different strategies, each with "
    "its cost, its risk, a NUMERIC decision criterion (a measurable threshold, e.g. 'coverage >= 40% over the next 20 "
    "resolved questions') and a decision date (YYYY-MM-DD); then recommend ONE of them with a clear reason. Build the "
    "phases from the recommended strategy, as executable, measurable steps (no slogans). "
    "Be concrete and brief. Arabic fields in short, simple Palestinian Arabic. Every assumption gets a "
    "confidence 0.5-0.95 (how sure it holds). overall confidence = probability that following this plan reaches the "
    "goal within the horizon (0.5-0.7; plans are bets). Answer ONLY with JSON: {\"title_ar\": \"...\", \"goal_ar\": "
    "\"...\", \"horizon\": \"...\", \"vision_ar\": \"1-2 lines\", \"decomposition\": [{\"part_ar\": \"...\", "
    "\"status\": \"fact|assumption|unknown\", \"basis\": [1]}], \"strategies\": [{\"name_ar\": \"...\", "
    "\"approach_ar\": \"...\", \"cost_ar\": \"...\", \"risk\": \"low|medium|high\", \"risk_ar\": \"...\", "
    "\"criterion_ar\": \"a number to judge by\", \"decide_by\": \"YYYY-MM-DD\"}], \"recommendation\": {\"pick\": 1, "
    "\"reason_ar\": \"...\"}, \"assumptions\": [{\"text_ar\": \"...\", "
    "\"confidence\": 0.7}], \"phases\": [{\"name_ar\": \"...\", \"goal_ar\": \"...\", \"weeks\": 2, \"milestones\": "
    "[\"...\"]}], \"risks\": [{\"risk_ar\": \"...\", \"likelihood\": \"low|medium|high\", \"impact\": \"low|medium|high\", "
    "\"mitigation_ar\": \"...\"}], \"next_actions\": [{\"action_ar\": \"...\", \"owner\": \"Allan|Othman\", \"when\": "
    "\"...\"}], \"kpis\": [\"...\"], \"open_questions\": [\"...\"], \"basis\": [1], \"confidence\": 0.6}")
_PREMORTEM = (
    "You are Othman doing a pre-mortem on the PLAN below: imagine it is three months later and it failed. Why? Add only "
    "risks the plan missed, name its single weakest assumption, and re-estimate the overall confidence (0.5-0.7). "
    "Arabic fields in short Palestinian Arabic. Answer ONLY with JSON: {\"failure_story_ar\": \"2 lines\", "
    "\"extra_risks\": [{\"risk_ar\": \"...\", \"likelihood\": \"low|medium|high\", \"impact\": \"low|medium|high\", "
    "\"mitigation_ar\": \"...\"}], \"weakest_assumption_ar\": \"...\", \"confidence\": 0.6}")
_REFINE = (
    "You are Othman revising the PLAN below with Allan's FEEDBACK. Keep what still holds, change what the feedback "
    "asks, keep the same JSON shape as the plan (title_ar, goal_ar, horizon, vision_ar, decomposition, strategies, "
    "recommendation, assumptions, phases, risks, "
    "next_actions, kpis, open_questions, basis, confidence 0.5-0.7) and add \"changes_ar\": [\"what changed\"]. "
    "Answer ONLY with JSON.")

N_STRATEGIES = 3
MAX_MEMORY_CHARS = 3000
PART_STATUSES = ("fact", "assumption", "unknown")
MAX_PARTS = 8
_AR_PART = {"fact": "حقيقة", "assumption": "افتراض", "unknown": "مش معروف"}
_REPAIR = (
    "You are Othman fixing the strategies of the PLAN below. The list MISSING says what is wrong. Return EXACTLY 3 "
    "genuinely different strategies, each with a CONCRETE cost_ar (hours or the exact work; money only with a source; never «غير محددة»), risk (low|medium|high), risk_ar, a NUMERIC criterion_ar (a "
    "measurable threshold) and decide_by (YYYY-MM-DD, after today's date), and one recommendation {pick: 1-3, reason_ar}. Arabic fields in "
    "short Palestinian Arabic. Answer ONLY with JSON: {\"strategies\": [...], \"recommendation\": {...}}")
_LEVELS = ("low", "medium", "high")
_AR_LEVEL = {"low": "منخفض", "medium": "متوسط", "high": "عالي"}


class StrategyError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clip(s, n: int) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _f(x, lo: float, hi: float, default: float) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        v = default
    return round(min(hi, max(lo, v)), 2)


def _level(x) -> str:
    x = str(x or "").strip().lower()
    return x if x in _LEVELS else "medium"


def _risks(xs) -> list[dict]:
    out = []
    for r in (xs or [])[:8]:
        if isinstance(r, dict) and str(r.get("risk_ar") or "").strip():
            out.append({"risk_ar": _clip(r["risk_ar"], 240), "likelihood": _level(r.get("likelihood")),
                        "impact": _level(r.get("impact")), "mitigation_ar": _clip(r.get("mitigation_ar"), 240)})
    return out


def _today() -> str:
    """Today in the owner's time zone, YYYY-MM-DD (a decision date before it is no decision date)."""
    from . import clock
    return clock.today().strftime("%Y-%m-%d")


def _date_or_empty(x) -> str:
    """A YYYY-MM-DD decision date, or '' when the model gave none or an invalid one."""
    m = re.search(r"20\d{2}-\d{2}-\d{2}", str(x or ""))
    if not m:
        return ""
    try:
        datetime.strptime(m.group(0), "%Y-%m-%d")
    except ValueError:
        return ""
    return m.group(0)


_VAGUE_COST = re.compile(r"غير\s*محدد|مش\s*محدد|غير\s*معروف|مش\s*معروف|\bunknown\b|\bTBD\b|\bn/?a\b", re.I)


def cost_is_concrete(cost: str) -> bool:
    """A cost says what it takes (hours, money, a code change, a review), not «غير محددة»."""
    c = (cost or "").strip()
    return bool(c) and not _VAGUE_COST.search(c)


def strategy_gaps(plan: dict) -> list[str]:
    """What the plan still lacks against Allan's rule: 3 strategies, a numeric criterion and a date each, one pick."""
    st = plan.get("strategies") or []
    gaps = []
    if len(st) < N_STRATEGIES:
        gaps.append(f"only {len(st)} of {N_STRATEGIES} strategies")
    gaps += [f"strategy {i}: no numeric criterion" for i, x in enumerate(st, 1) if not x["criterion_numeric"]]
    gaps += [f"strategy {i}: no decision date" for i, x in enumerate(st, 1) if not x["decide_by"]]
    gaps += [f"strategy {i}: decision date {x['decide_by']} is in the past" for i, x in enumerate(st, 1)
             if x["decide_by"] and x["decide_by"] < _today()]
    gaps += [f"strategy {i}: no concrete cost" for i, x in enumerate(st, 1) if not cost_is_concrete(x["cost_ar"])]
    if not plan.get("recommendation"):
        gaps.append("no recommendation with a reason")
    return gaps


def normalize(raw: dict, goal: str, sources: list[dict]) -> dict:
    """Model JSON -> a clean plan (every field bounded; confidences clamped; unknown source numbers dropped)."""
    raw = raw if isinstance(raw, dict) else {}
    nums = {s["n"] for s in sources}
    phases = []
    for p in (raw.get("phases") or [])[:5]:
        if isinstance(p, dict) and str(p.get("name_ar") or "").strip():
            phases.append({"name_ar": _clip(p["name_ar"], 120), "goal_ar": _clip(p.get("goal_ar"), 240),
                           "weeks": int(_f(p.get("weeks"), 1, 52, 2)),
                           "milestones": [_clip(m, 200) for m in (p.get("milestones") or []) if str(m).strip()][:5]})
    decomposition = []
    for d in (raw.get("decomposition") or [])[:MAX_PARTS]:
        if not (isinstance(d, dict) and str(d.get("part_ar") or "").strip()):
            continue
        status = str(d.get("status") or "").strip().lower()
        status = status if status in PART_STATUSES else "unknown"
        basis = sorted({int(_f(b, 0, 99, 0)) for b in (d.get("basis") or [])} & nums)
        if status == "fact" and not basis:        # a «fact» with no real source is only an assumption
            status = "assumption"
        decomposition.append({"part_ar": _clip(d["part_ar"], 200), "status": status, "basis": basis})
    strategies = []
    for x in (raw.get("strategies") or [])[:N_STRATEGIES]:
        if not (isinstance(x, dict) and str(x.get("name_ar") or "").strip()):
            continue
        crit = _clip(x.get("criterion_ar"), 200)
        decide = _date_or_empty(x.get("decide_by"))
        strategies.append({"name_ar": _clip(x["name_ar"], 120), "approach_ar": _clip(x.get("approach_ar"), 240),
                           "cost_ar": _clip(x.get("cost_ar"), 160), "risk": _level(x.get("risk")),
                           "risk_ar": _clip(x.get("risk_ar"), 200), "criterion_ar": crit,
                           "criterion_numeric": bool(re.search(r"\d", crit)), "decide_by": decide})
    rec = raw.get("recommendation") if isinstance(raw.get("recommendation"), dict) else {}
    pick = int(_f(rec.get("pick"), 0, 99, 0))
    recommendation = ({"pick": pick, "reason_ar": _clip(rec.get("reason_ar"), 300)}
                      if 1 <= pick <= len(strategies) and str(rec.get("reason_ar") or "").strip() else None)
    plan = {
        "title_ar": _clip(raw.get("title_ar") or goal, 120),
        "goal_ar": _clip(raw.get("goal_ar") or goal, 400),
        "horizon": _clip(raw.get("horizon") or "90 days", 40),
        "vision_ar": _clip(raw.get("vision_ar"), 300),
        "decomposition": decomposition,
        "strategies": strategies,
        "recommendation": recommendation,
        "assumptions": [{"text_ar": _clip(a.get("text_ar"), 240), "confidence": _f(a.get("confidence"), 0.5, 0.95, 0.6)}
                        for a in (raw.get("assumptions") or [])[:8]
                        if isinstance(a, dict) and str(a.get("text_ar") or "").strip()],
        "phases": phases,
        "risks": _risks(raw.get("risks")),
        "next_actions": [{"action_ar": _clip(a.get("action_ar"), 240),
                          "owner": "Othman" if str(a.get("owner", "")).lower().startswith("oth") else "Allan",
                          "when": _clip(a.get("when"), 40)}
                         for a in (raw.get("next_actions") or [])[:7]
                         if isinstance(a, dict) and str(a.get("action_ar") or "").strip()],
        "kpis": [_clip(k, 160) for k in (raw.get("kpis") or []) if str(k).strip()][:6],
        "open_questions": [_clip(q, 200) for q in (raw.get("open_questions") or []) if str(q).strip()][:5],
        "basis": [s for s in sources if s["n"] in {int(_f(b, 0, 99, 0)) for b in (raw.get("basis") or [])} & nums],
        "confidence": _f(raw.get("confidence"), PLAN_FLOOR, PLAN_CAP, PLAN_FLOOR),
    }
    if raw.get("changes_ar"):
        plan["changes_ar"] = [_clip(c, 200) for c in raw["changes_ar"] if str(c).strip()][:6]
    plan["uncertain"] = plan["confidence"] < IDK_THRESHOLD
    return plan


class StrategyStore:
    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(
                "CREATE TABLE IF NOT EXISTS plans (id TEXT PRIMARY KEY, goal TEXT NOT NULL, title TEXT NOT NULL, "
                "status TEXT NOT NULL DEFAULT 'draft', version INTEGER NOT NULL DEFAULT 1, plan TEXT NOT NULL, "
                "history TEXT NOT NULL DEFAULT '[]', confidence REAL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS counters (day TEXT, name TEXT, n INTEGER, PRIMARY KEY (day, name));")
            self._db.commit()

    def _row(self, r) -> dict:
        d = dict(r)
        d["plan"] = json.loads(d["plan"])
        d["history"] = json.loads(d["history"] or "[]")
        return d

    def save_new(self, goal: str, plan: dict) -> dict:
        pid = "pl_" + hashlib.sha256(f"{goal}|{_now()}|{id(plan)}".encode()).hexdigest()[:10]
        now = _now()
        with self._lock:
            self._db.execute("INSERT INTO plans(id, goal, title, plan, confidence, created_at, updated_at) "
                             "VALUES(?,?,?,?,?,?,?)", (pid, goal, plan["title_ar"], json.dumps(plan, ensure_ascii=False),
                                                       plan["confidence"], now, now))
            self._db.commit()
        return self.get(pid)

    def update(self, pid: str, plan: dict, feedback: str) -> dict:
        cur = self.get(pid)
        if cur is None:
            raise StrategyError("no such plan")
        hist = (cur["history"] + [{"version": cur["version"], "plan": cur["plan"], "feedback": _clip(feedback, 400),
                                   "at": cur["updated_at"]}])[-MAX_VERSIONS:]
        with self._lock:
            self._db.execute("UPDATE plans SET plan=?, title=?, version=version+1, history=?, confidence=?, "
                             "updated_at=? WHERE id=?", (json.dumps(plan, ensure_ascii=False), plan["title_ar"],
                                                         json.dumps(hist, ensure_ascii=False), plan["confidence"],
                                                         _now(), pid))
            self._db.commit()
        return self.get(pid)

    def set_status(self, pid: str, status: str) -> dict:
        if status not in ("draft", "active", "archived"):
            raise StrategyError("bad status")
        with self._lock:
            self._db.execute("UPDATE plans SET status=?, updated_at=? WHERE id=?", (status, _now(), pid))
            self._db.commit()
        p = self.get(pid)
        if p is None:
            raise StrategyError("no such plan")
        return p

    def delete(self, pid: str) -> bool:
        with self._lock:
            n = self._db.execute("DELETE FROM plans WHERE id=?", (pid,)).rowcount
            self._db.commit()
        return bool(n)

    def get(self, pid: str) -> dict | None:
        with self._lock:
            r = self._db.execute("SELECT * FROM plans WHERE id=?", (pid,)).fetchone()
        return self._row(r) if r else None

    def list(self, limit: int = 30) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM plans ORDER BY updated_at DESC LIMIT ?", (int(limit),)).fetchall()
        return [self._row(r) for r in rows]

    def count(self, name: str, day: str) -> int:
        with self._lock:
            r = self._db.execute("SELECT n FROM counters WHERE day=? AND name=?", (day, name)).fetchone()
        return int(r["n"]) if r else 0

    def bump(self, name: str, day: str) -> None:
        with self._lock:
            self._db.execute("INSERT INTO counters(day, name, n) VALUES(?,?,1) ON CONFLICT(day, name) DO UPDATE SET "
                             "n = n + 1", (day, name))
            self._db.commit()


class Strategist:
    def __init__(self, store: StrategyStore, *, model, library=None, notes=None, daily_plans: int = DAILY_PLANS):
        self.store, self.model, self.library, self.notes = store, model, library, notes
        self.daily_plans = daily_plans

    def _day(self) -> str:
        from .tasks import local_tz
        return datetime.now(timezone.utc).astimezone(local_tz()).strftime("%Y-%m-%d")

    def _model(self):
        from .roles import unwrap
        m = unwrap(self.model)
        if m is None or not callable(getattr(m, "complete_json", None)):
            raise StrategyError("planning needs a real model (the routine Groq model), not the stub")
        return m

    def _budget(self) -> None:
        day = self._day()
        if self.store.count("plans", day) >= self.daily_plans:
            raise StrategyError(f"today's planning limit is reached ({self.daily_plans} a day)")
        self.store.bump("plans", day)

    def _sources(self, goal: str) -> list[dict]:
        if self.library is None and self.notes is None:
            return []
        try:
            from .retrieve import search_knowledge
            hits = search_knowledge(goal, library=self.library, notes=self.notes, model=None, k=5)
        except Exception as e:
            log.info("strategy: no sources (%s)", type(e).__name__)
            return []
        return [{"n": i + 1, "id": h.book_id, "title": _clip(h.title, 100), "where": h.locator,
                 "text": _clip(h.text, 700)} for i, h in enumerate(hits)]

    def _call(self, system: str, user: dict, max_tokens: int) -> dict:
        raw = self._model().complete_json(system, json.dumps(user, ensure_ascii=False), max_tokens=max_tokens,
                                          temperature=0.2)
        try:
            out = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return out if isinstance(out, dict) else {}

    def build(self, goal: str, *, horizon: str = "", deep: bool = True, memory: str = "") -> dict:
        from .notes import refuse_secrets
        goal = _clip(refuse_secrets((goal or "").strip()), MAX_GOAL)
        if len(goal) < 4:
            raise StrategyError("write the goal in a sentence")
        self._model()
        self._budget()
        sources = self._sources(goal)
        payload = {"goal": goal, "horizon": horizon or "90 days", "sources": sources}
        if memory:                               # dated figures from Othman's permanent memory beat older lessons
            payload["memory"] = _clip(memory, MAX_MEMORY_CHARS)
            payload["memory_rule"] = ("MEMORY holds dated figures. Quote a figure as a fact only with its date, "
                                      "prefer the newest dated figure over any older one in SOURCES, and never "
                                      "invent people, teams or numbers that are in neither.")
        raw = self._call(_DRAFT, payload, 2200)
        if not raw:
            raise StrategyError("the model did not return a plan; try again shortly")
        plan = normalize(raw, goal, sources)
        if strategy_gaps(plan):                 # one repair call: 3 strategies, numeric criteria, dates, one pick
            try:
                fix = self._call(_REPAIR, {"plan": plan, "missing": strategy_gaps(plan)}, 1200)
            except Exception as e:
                log.info("strategy: repair skipped (%s)", type(e).__name__)
                fix = {}
            if fix:
                fixed = normalize({**raw, "strategies": fix.get("strategies") or raw.get("strategies"),
                                   "recommendation": fix.get("recommendation") or raw.get("recommendation")},
                                  goal, sources)
                if len(strategy_gaps(fixed)) < len(strategy_gaps(plan)):
                    plan = fixed
        if deep:
            try:
                pm = self._call(_PREMORTEM, {"plan": plan}, 900)
            except Exception as e:
                log.info("strategy: pre-mortem skipped (%s)", type(e).__name__)
                pm = {}
            if pm:
                plan["premortem"] = {"failure_story_ar": _clip(pm.get("failure_story_ar"), 300),
                                     "weakest_assumption_ar": _clip(pm.get("weakest_assumption_ar"), 240)}
                plan["risks"] = (plan["risks"] + _risks(pm.get("extra_risks")))[:10]
                # the pre-mortem can only LOWER the confidence (it looks for failure, not for comfort)
                plan["confidence"] = min(plan["confidence"], _f(pm.get("confidence"), PLAN_FLOOR, PLAN_CAP,
                                                                plan["confidence"]))
                plan["uncertain"] = plan["confidence"] < IDK_THRESHOLD
        plan["mode"] = "deep" if deep else "quick"
        return self.store.save_new(goal, plan)

    def refine(self, pid: str, feedback: str) -> dict:
        from .notes import refuse_secrets
        cur = self.store.get(pid)
        if cur is None:
            raise StrategyError("no such plan")
        feedback = _clip(refuse_secrets((feedback or "").strip()), MAX_GOAL)
        if len(feedback) < 3:
            raise StrategyError("write what to change")
        self._model()
        self._budget()
        raw = self._call(_REFINE, {"plan": cur["plan"], "feedback": feedback}, 2200)
        if not raw:
            raise StrategyError("the model did not return a revised plan; try again shortly")
        plan = normalize(raw, cur["goal"], cur["plan"].get("basis") or [])
        plan["mode"] = "refined"
        return self.store.update(pid, plan, feedback)


UNSOURCED_COST_AR = "غير محددة (تقدير نوعي بلا رقم موثّق)"
UNSOURCED_ASSUMPTION_AR = "تقدير نوعي بلا رقم موثّق"
_MONEY_RE = re.compile(
    r"[$€£₪]\s*\d|\d[\d,.]*\s*(?:[$€£₪]|دولار|دولارات|شيكل|يورو|USD|EUR|ILS|\busd\b)", re.I)
_SOURCE_MARK_RE = re.compile(r"مصدر|المصدر|\bsource\b|حسب\s+(?:ملف|تقرير|درس)", re.I)


def honest_cost(cost: str) -> str:
    """A money amount in a strategy's cost with no written source is a made-up figure (live test 28/12: «$200»,
    «$100», «$150»): show it as unspecified instead. Qualitative costs («منخفضة»، «وقت بس») stay as they are."""
    c = (cost or "").strip()
    if not c:
        return "مش محددة"
    if _MONEY_RE.search(c) and not _SOURCE_MARK_RE.search(c):
        return UNSOURCED_COST_AR
    return c


def format_plan(rec: dict) -> str:
    p = rec["plan"]
    lines = [f"🧭 {p['title_ar']} (نسخة {rec['version']}، {rec['id']})"]
    if p.get("uncertain"):
        lines.append("ما بعرف بشكل أكيد إنها رح توصلنا، فاعتبرها مسودة للنقاش.")
    lines.append(f"الهدف: {p['goal_ar']}")
    lines.append(f"المدة: {p['horizon']}")
    if p.get("vision_ar"):
        lines.append(f"الرؤية: {p['vision_ar']}")
    if p.get("decomposition"):
        lines.append("التفكيك من الصفر:")
        lines += [f"• {d['part_ar']} ({_AR_PART[d['status']]}"
                  + (f"، مصدر {', '.join(str(b) for b in d['basis'])}" if d["basis"] else "") + ")"
                  for d in p["decomposition"]]
    if p["assumptions"]:
        lines.append("الافتراضات:")
        # the model's own confidence in an assumption has no source: no percentage (live test 28/12: 85%, 75%, 70%)
        lines += [f"• {a['text_ar']} ({UNSOURCED_ASSUMPTION_AR})" for a in p["assumptions"]]
    strategies = p.get("strategies") or []
    if strategies or "strategies" in p:
        lines.append(f"الاستراتيجيات ({len(strategies)} من {N_STRATEGIES}):")
        for i, st in enumerate(strategies, 1):
            lines.append(f"{i}) {st['name_ar']}" + (f": {st['approach_ar']}" if st["approach_ar"] else ""))
            cost = honest_cost(st["cost_ar"]) if cost_is_concrete(st["cost_ar"]) else "⚠️ ناقص كلفة محددة"
            lines.append(f"   الكلفة: {cost} · المخاطرة: {_AR_LEVEL[st['risk']]}"
                         + (f" ({st['risk_ar']})" if st["risk_ar"] else ""))
            crit = st["criterion_ar"] if st["criterion_numeric"] else "⚠️ ناقص معيار رقمي"
            when = st["decide_by"] or "⚠️ ناقص موعد"
            if st["decide_by"] and st["decide_by"] < _today():
                when = f"⚠️ {st['decide_by']} موعد فات، لازم يتحدد من جديد"
            lines.append(f"   معيار الحكم: {crit} · موعد الحكم: {when}")
        if len(strategies) < N_STRATEGIES:
            lines.append(f"⚠️ طلع {len(strategies)} بس من {N_STRATEGIES} استراتيجيات، فالخطة ناقصة.")
        rec = p.get("recommendation")
        if rec:
            lines.append(f"ترشيحي: {rec['pick']}) {strategies[rec['pick'] - 1]['name_ar']}، لأنه {rec['reason_ar']}")
        else:
            lines.append("⚠️ ما في ترشيح بسبب واضح.")
    for i, ph in enumerate(p["phases"], 1):
        lines.append(f"المرحلة {i}: {ph['name_ar']} ({ph['weeks']} أسابيع)")
        if ph["goal_ar"]:
            lines.append(f"  الهدف: {ph['goal_ar']}")
        lines += [f"  ◦ {m}" for m in ph["milestones"]]
    if p["risks"]:
        lines.append("المخاطر:")
        lines += [f"• {r['risk_ar']} (احتمال {_AR_LEVEL[r['likelihood']]}، أثر {_AR_LEVEL[r['impact']]})"
                  + (f" ← {r['mitigation_ar']}" if r["mitigation_ar"] else "") for r in p["risks"]]
    if p.get("premortem", {}).get("weakest_assumption_ar"):
        lines.append(f"أضعف افتراض: {p['premortem']['weakest_assumption_ar']}")
    if p["next_actions"]:
        lines.append("الخطوات الجاية:")
        lines += [f"• {a['action_ar']} ({'علان' if a['owner'] == 'Allan' else 'عثمان'}"
                  + (f"، {a['when']}" if a["when"] else "") + ")" for a in p["next_actions"]]
    if p["kpis"]:
        lines.append("كيف بنقيس: " + "؛ ".join(p["kpis"]))
    if p["open_questions"]:
        lines.append("أسئلة مفتوحة:")
        lines += [f"• {q}" for q in p["open_questions"]]
    if p["basis"]:
        lines.append("من مصادرك: " + "، ".join(s["title"] for s in p["basis"]))
    lines.append(f"ثقتي إنها بتوصلنا للهدف بوقته: {round(100 * p['confidence'])}%")
    lines.append(DISCLAIMER_AR)
    return "\n".join(lines)


def default_path(env=None) -> Path:
    from .paths import app_data_dir
    return app_data_dir(env) / "strategy.sqlite3"
