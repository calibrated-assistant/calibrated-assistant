"""Learning from each new Mizan resolution (Allan's spec, 27 Dec 2026). PROPOSES only.

After every new resolution on Mizan:
1. Log the question, Othman's answer, his confidence and the outcome (local JSONL, one line per question id;
   a question is logged once, so a rerun never double-counts).
2. Extract ONE measurable lesson from it: a statement, the metric that tests it, a target and a window.
   The lesson goes to a proposals file with status «proposed». This module never applies a lesson to Othman's
   rules, prompts, caps or skills: Allan decides. There is no `apply` here on purpose.
3. The correction factor α (p' = 0.5 + α (p - 0.5), calibration.MIZAN_ALPHA) is updated WEEKLY only:
       α_new = 0.7 · α_old + 0.3 · α_week
   where α_week is the Brier-optimal shrinkage for that week's answered, resolved questions
   (α_week = Σ d·(y - 0.5) / Σ d², d = raw confidence - 0.5, y = 1 if the answer was right).
   During the corrector week the daily α stays fixed (0.672 unless Allan approved another value). The weekly α_new
   is stored as a PROPOSAL; the daily α changes only through `AlphaState.approve(...)`, which Allan's approval calls.
4. A weekly report of three lines Allan can read in thirty seconds, checked against the acceptance targets:
   confidence gap ≤ 7 points, ECE ≤ 0.12, coverage ≥ 40%, zero wrong answers above 90% without a source.

Self-learning and the radar stay OFF as automatic actions: nothing here is scheduled or started by itself; it runs
when called (CLI `calibrated-assistant learn ...`, or a future switch Allan turns on). Standard library only, no
model call, nothing sent anywhere.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import calibration

DAILY_ALPHA = calibration.MIZAN_ALPHA          # 0.672 (Othman Week 1)
OLD_WEIGHT, WEEK_WEIGHT = 0.7, 0.3
ALPHA_FLOOR, ALPHA_CEIL = 0.2, 1.0
MIN_WEEK_ANSWERED = 5                          # fewer answered resolutions: α_week = α_old (no evidence, no change)

TARGET_GAP_POINTS = 7.0
TARGET_ECE = 0.12
TARGET_COVERAGE = 0.40
HIGH_CONF = 0.90
OVERCONF = 0.80

BINS = ((0.5, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 0.9), (0.9, 1.0001))   # Mizan's calibration bins


def _now() -> datetime:
    return datetime.now(timezone.utc)


def iso_week(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def week_bounds(week: str) -> tuple[date, date]:
    y, w = week.split("-W")
    start = date.fromisocalendar(int(y), int(w), 1)
    return start, start + timedelta(days=6)


@dataclass
class Resolution:
    qid: str
    question: str
    answer: str                    # "yes" | "no" | "idk"
    confidence: float              # the confidence Othman declared on Mizan (0.5-1.0)
    outcome: bool | None           # the resolved truth (None: resolved, but the public record does not show it)
    resolved_at: str               # ISO date or datetime
    category: str = "future_event"
    has_source: bool = False       # did the answer rest on a checked source?
    raw_confidence: float | None = None   # before α shrinkage, when known

    @property
    def answered(self) -> bool:
        return self.answer in ("yes", "no")

    @property
    def correct(self) -> bool | None:
        if not self.answered or self.outcome is None:
            return None
        return (self.answer == "yes") == bool(self.outcome)

    @property
    def resolved_date(self) -> date:
        return date.fromisoformat(self.resolved_at[:10])

    @classmethod
    def from_dict(cls, d: dict) -> "Resolution":
        ans = str(d.get("answer", "idk")).strip().lower()
        if ans not in ("yes", "no", "idk"):
            raise ValueError(f"answer must be yes/no/idk, got {ans!r}")
        conf = float(d.get("confidence", 0.5))
        if not 0.0 <= conf <= 1.0:
            raise ValueError("confidence must be in [0, 1]")
        return cls(qid=str(d["qid"]), question=str(d.get("question", ""))[:500], answer=ans, confidence=conf,
                   outcome=None if d.get("outcome") is None else bool(d["outcome"]),
                   resolved_at=str(d["resolved_at"]),
                   category=str(d.get("category", "future_event")), has_source=bool(d.get("has_source", False)),
                   raw_confidence=None if d.get("raw_confidence") is None else float(d["raw_confidence"]))


# ------------------------------------------------------------------ storage

def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


class ResolutionLog:
    """resolutions.jsonl: one line per question id, appended once."""

    def __init__(self, path: Path | str):
        self.path = Path(path)

    def all(self) -> list[Resolution]:
        if not self.path.exists():
            return []
        out = []
        for ln in self.path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                out.append(Resolution.from_dict(json.loads(ln)))
        return out

    def ids(self) -> set[str]:
        return {r.qid for r in self.all()}

    def record(self, rec: Resolution) -> bool:
        """Append `rec` unless its question id is already logged. True when it was new."""
        if rec.qid in self.ids():
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(rec), ensure_ascii=False) + "\n")
        return True


@dataclass
class Lesson:
    id: str
    qid: str
    kind: str
    text_ar: str
    metric: str
    target: str
    window: str
    created_at: str
    status: str = "proposed"       # only Allan changes this (approved / rejected), outside this module


def extract_lesson(rec: Resolution, *, now: datetime | None = None) -> Lesson:
    """ONE measurable lesson from one resolution. Deterministic, no model call."""
    c = rec.confidence
    pct = round(c * 100)
    cat = rec.category
    if not rec.answered:
        kind = "idk_resolved"
        told = ("" if rec.outcome is None else f" والجواب طلع {'نعم' if rec.outcome else 'لا'}")
        text = (f"بفئة {cat} قلت «ما بعرف»{told}. "
                "ابحث عن مصدر بيقدر يحسم هالنوع قبل ما تقول «ما بعرف» المرة الجاية.")
        metric = f"التغطية بفئة {cat} على آخر 10 أسئلة محسومة"
        target = "≥ 40% بدون ما تنزل الدقة تحت 55%"
    elif rec.correct is None:
        kind = "outcome_unknown"
        text = f"جاوبت بثقة {pct}% بفئة {cat}، والنتيجة مش ظاهرة بالسجل العام لسا. ما في درس قبل ما تبين."
        metric = f"النتيجة الرسمية لهالسؤال بفئة {cat}"
        target = "تنقرا من سجل الحسم قبل أي درس"
    elif rec.correct is False and c > HIGH_CONF and not rec.has_source:
        kind = "high_conf_wrong_unsourced"
        text = f"غلطت بثقة {pct}% بفئة {cat} بدون مصدر. فوق 90% ممنوع بدون مصدر مفحوص."
        metric = f"عدد الأجوبة الغلط فوق 90% بلا مصدر بفئة {cat}"
        target = "صفر"
    elif rec.correct is False and c >= OVERCONF:
        kind = "overconfident_wrong"
        text = f"غلطت بثقة {pct}% بفئة {cat}. خفّف الثقة بهالفئة لحد ما الدقة تلحقها."
        metric = f"دقة الأجوبة اللي ثقتها ≥ 80% بفئة {cat} على آخر 10"
        target = "≥ 80%"
    elif rec.correct is False:
        kind = "wrong"
        text = f"غلطت بثقة {pct}% بفئة {cat}. قارن الثقة بالدقة الفعلية بهالفئة."
        metric = f"فجوة الثقة (متوسط الثقة − الدقة) بفئة {cat} هالأسبوع"
        target = "≤ 7 نقاط"
    elif c < 0.6:
        kind = "underconfident_right"
        text = f"صح بثقة {pct}% بس بفئة {cat}. إذا تكرر، الثقة هون أوطى من اللازم."
        metric = f"دقة الأجوبة بين 50% و60% ثقة بفئة {cat} على آخر 10"
        target = "بين 50% و60% (إذا أعلى، ارفع الثقة شوي)"
    else:
        kind = "right"
        text = f"صح بثقة {pct}% بفئة {cat}. ثبّت نفس طريقة التحقق."
        metric = f"ECE بفئة {cat} هالأسبوع"
        target = "≤ 0.12"
    now = now or _now()
    lid = hashlib.sha1(f"{rec.qid}|{kind}".encode()).hexdigest()[:12]
    return Lesson(id=lid, qid=rec.qid, kind=kind, text_ar=text, metric=metric, target=target,
                  window="الأسبوع الجاي أو آخر 10 أسئلة بالفئة، أيهم أول", created_at=now.isoformat())


class LessonProposals:
    """proposals.jsonl: lessons waiting for Allan. Appended once per lesson id; never applied here."""

    def __init__(self, path: Path | str):
        self.path = Path(path)

    def all(self) -> list[dict]:
        if not self.path.exists():
            return []
        return [json.loads(ln) for ln in self.path.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def propose(self, lesson: Lesson) -> bool:
        if any(x["id"] == lesson.id for x in self.all()):
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(asdict(lesson), ensure_ascii=False) + "\n")
        return True


# ------------------------------------------------------------------ α

def raw_confidence(rec: Resolution, alpha_daily: float) -> float:
    if rec.raw_confidence is not None:
        return rec.raw_confidence
    if alpha_daily <= 0:
        return rec.confidence
    return min(1.0, 0.5 + (rec.confidence - 0.5) / alpha_daily)   # invert p' = 0.5 + α (p - 0.5)


def alpha_week(recs: list[Resolution], alpha_daily: float, alpha_old: float) -> tuple[float, str]:
    """Brier-optimal α for one week's answered resolutions; α_old when there is too little evidence."""
    ans = [r for r in recs if r.answered]
    if len(ans) < MIN_WEEK_ANSWERED:
        return alpha_old, f"{len(ans)} answered (< {MIN_WEEK_ANSWERED}): α_week = α_old"
    num = den = 0.0
    for r in ans:
        d = raw_confidence(r, alpha_daily) - 0.5
        num += d * ((1.0 if r.correct else 0.0) - 0.5)
        den += d * d
    if den <= 1e-12:
        return alpha_old, "no spread in confidence: α_week = α_old"
    a = max(ALPHA_FLOOR, min(ALPHA_CEIL, num / den))
    return a, f"least squares over {len(ans)} answered: {num / den:.4f} -> clamped {a:.4f}"


def blend(alpha_old: float, a_week: float) -> float:
    return round(OLD_WEIGHT * alpha_old + WEEK_WEIGHT * a_week, 4)


@dataclass
class AlphaState:
    alpha_daily: float = DAILY_ALPHA
    week: str = ""                         # the corrector week the daily α belongs to
    proposed: dict | None = None           # {"week", "alpha_old", "alpha_week", "alpha_new", "basis"}
    history: list = field(default_factory=list)

    @classmethod
    def load(cls, path: Path | str) -> "AlphaState":
        p = Path(path)
        if not p.exists():
            return cls()
        return cls(**json.loads(p.read_text(encoding="utf-8")))

    def save(self, path: Path | str) -> None:
        _atomic_write(Path(path), json.dumps(asdict(self), ensure_ascii=False, indent=1))

    def daily(self) -> float:
        """The α used every day. It does not move during the corrector week."""
        return self.alpha_daily

    def close_week(self, week: str, recs: list[Resolution]) -> dict:
        """Compute α_new for `week` and store it as a PROPOSAL. alpha_daily is unchanged."""
        start, end = week_bounds(week)
        wk = [r for r in recs if start <= r.resolved_date <= end]
        a_week, basis = alpha_week(wk, self.alpha_daily, self.alpha_daily)
        self.proposed = {"week": week, "alpha_old": self.alpha_daily, "alpha_week": round(a_week, 4),
                         "alpha_new": blend(self.alpha_daily, a_week), "basis": basis}
        return self.proposed

    def approve(self, *, approved_by: str, note: str = "") -> float:
        """Allan's approval: the proposed α_new becomes the daily α from the next corrector week."""
        if not self.proposed:
            raise ValueError("no α proposal to approve")
        if approved_by.strip().lower() not in ("allan", "علان"):
            raise PermissionError("only Allan approves a new α")
        self.history.append({**self.proposed, "approved_by": approved_by, "note": note,
                             "approved_at": _now().isoformat()})
        self.alpha_daily = self.proposed["alpha_new"]
        self.week = ""
        self.proposed = None
        return self.alpha_daily


# ------------------------------------------------------------------ weekly metrics and report

def week_metrics(recs: list[Resolution]) -> dict:
    n = len(recs)
    ans = [r for r in recs if r.answered]
    a = len(ans)
    acc = (sum(1 for r in ans if r.correct) / a) if a else None
    mc = (sum(r.confidence for r in ans) / a) if a else None
    ece = None
    if a:
        tot = 0.0
        for lo, hi in BINS:
            b = [r for r in ans if lo <= r.confidence < hi]
            if b:
                tot += len(b) * abs(sum(1 for r in b if r.correct) / len(b) - sum(r.confidence for r in b) / len(b))
        ece = tot / a
    unsourced = sum(1 for r in ans if r.correct is False and r.confidence > HIGH_CONF and not r.has_source)
    return {
        "resolved": n, "answered": a, "idk": n - a,
        "coverage": (a / n) if n else None,
        "accuracy": acc, "mean_confidence": mc,
        "gap_points": None if acc is None else abs(mc - acc) * 100,
        "ece": ece, "wrong_above_90_unsourced": unsourced,
    }


def acceptance(m: dict) -> dict:
    return {
        "gap": m["gap_points"] is not None and m["gap_points"] <= TARGET_GAP_POINTS,
        "ece": m["ece"] is not None and m["ece"] <= TARGET_ECE,
        "coverage": m["coverage"] is not None and m["coverage"] >= TARGET_COVERAGE,
        "unsourced_90": m["wrong_above_90_unsourced"] == 0,
    }


def _mark(ok: bool) -> str:
    return "✅" if ok else "❌"


def _p(x) -> str:
    return "—" if x is None else f"{x * 100:.1f}%"


def weekly_report(week: str, recs: list[Resolution], state: AlphaState, lesson: str = "") -> str:
    """Three lines, readable in thirty seconds."""
    m, ok = week_metrics(recs), None
    ok = acceptance(m)
    gap = "—" if m["gap_points"] is None else f"{m['gap_points']:.1f}"
    ece = "—" if m["ece"] is None else f"{m['ece']:.3f}"
    l1 = (f"أسبوع {week}: انحسم {m['resolved']}، جاوب {m['answered']}، «ما بعرف» {m['idk']}، "
          f"التغطية {_p(m['coverage'])} {_mark(ok['coverage'])} (الهدف ≥40%).")
    l2 = (f"الثقة {_p(m['mean_confidence'])} مقابل الدقة {_p(m['accuracy'])}: فجوة {gap} نقطة {_mark(ok['gap'])} "
          f"(≤7)، ECE {ece} {_mark(ok['ece'])} (≤0.12)، غلط فوق 90% بلا مصدر {m['wrong_above_90_unsourced']} "
          f"{_mark(ok['unsourced_90'])} (0).")
    pr = state.proposed
    a_txt = (f"α اليومي {state.daily():.3f} ثابت هالأسبوع؛ المقترح {pr['alpha_new']:.3f} (ما بيتطبق بدون موافقتك)"
             if pr else f"α اليومي {state.daily():.3f} ثابت، ما في اقتراح لسا")
    l3 = a_txt + (f". درس الأسبوع: {lesson}" if lesson else ".")
    return "\n".join((l1, l2, l3))


# ------------------------------------------------------------------ one call per new resolution

class ResolutionLearner:
    """Ties the pieces together. Each method is explicit; nothing runs by itself."""

    def __init__(self, folder: Path | str):
        self.folder = Path(folder)
        self.log = ResolutionLog(self.folder / "resolutions.jsonl")
        self.proposals = LessonProposals(self.folder / "lesson_proposals.jsonl")
        self.state_path = self.folder / "alpha_state.json"

    def state(self) -> AlphaState:
        return AlphaState.load(self.state_path)

    def on_resolution(self, rec: Resolution, *, now: datetime | None = None) -> Lesson | None:
        """Log a new resolution and propose its one lesson. None when it was already logged."""
        if not self.log.record(rec):
            return None
        lesson = extract_lesson(rec, now=now)
        self.proposals.propose(lesson)
        st = self.state()
        if not st.week:
            st.week = iso_week(rec.resolved_date)
            st.save(self.state_path)
        return lesson

    def close_week(self, week: str) -> tuple[dict, str]:
        st = self.state()
        prop = st.close_week(week, self.log.all())
        st.save(self.state_path)
        start, end = week_bounds(week)
        wk = [r for r in self.log.all() if start <= r.resolved_date <= end]
        lessons = [x for x in self.proposals.all() if x["qid"] in {r.qid for r in wk}]
        priority = ("high_conf_wrong_unsourced", "overconfident_wrong", "wrong", "idk_resolved",
                    "underconfident_right", "right", "outcome_unknown")
        lessons.sort(key=lambda x: priority.index(x["kind"]) if x["kind"] in priority else 99)
        top = lessons[0]["text_ar"] if lessons else ""
        return prop, weekly_report(week, wk, st, top)


def latest_lesson(folder: Path | str) -> tuple[Resolution, dict] | None:
    """The newest logged resolution and its proposed lesson (read-only), or None when nothing is logged."""
    L = ResolutionLearner(folder)
    recs = L.log.all()
    if not recs:
        return None
    last = max(recs, key=lambda r: (r.resolved_at, r.qid))
    les = next((x for x in L.proposals.all() if x["qid"] == last.qid), None)
    return last, (les or asdict(extract_lesson(last)))


def format_latest_lesson(item: tuple[Resolution, dict] | None) -> str:
    if item is None:
        return "ما في حسم مسجّل عندي لسا، فما عندي درس من آخر حسم."
    r, les = item
    return (f"درس من آخر حسم ({r.qid}، انحسم {r.resolved_at[:10]}):\n"
            f"- الدرس: {les['text_ar']}\n- القياس: {les['metric']} → {les['target']}\n"
            f"- الحالة: مقترح بس، ما بيتطبق على قواعدي إلا بموافقة علان.")


def default_folder(env=None, memory_dir=None) -> Path:
    """<work folder>/learning/resolutions, next to memory/ (same work folder as the persistent memory)."""
    from . import persistent_memory as pm
    return pm.memory_root(env=env, memory_dir=memory_dir).parent / "learning" / "resolutions"
