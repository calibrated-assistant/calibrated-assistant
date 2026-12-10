"""Othman's reflection journal (التأمل الذاتي): he looks back at his own day and writes down what he learned.

What a reflection reads (all local, read-only): the last day's background tasks (kind, status, confidence, error),
his recent learning gaps, the latest radar papers, his skills by status, and (only when the host passes it) a few
redacted lines of recent conversation. What it writes: one journal entry with a summary, what went well / wrong,
lessons, insights, questions for the owner, the next focus, and at most two DRAFT skills.

Calibration rules (Othman's philosophy):
* a reflection is Othman judging himself: every lesson and insight is a HYPOTHESIS, capped at 0.70 confidence and
  labelled so; the entry says so in its own text;
* draft skills are saved with no code (status LEARNED) and the tag "reflection": they are never shown to the model in
  answers (skills.usable needs TESTED + the owner's OK);
* nothing is sent anywhere; nothing in his code, settings or site list changes.

Budget: one model call per reflection, counted in the shared self-learning daily budget (learning.DAILY_CALLS).
The automatic reflection runs once a day from 22:00 (Jerusalem time) only while self-learning is ON; the owner can
ask for one at any time ("تأمل الآن"), at most DAILY_MAX a day in total.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)

REFLECT_CAP = 0.70
REFLECT_FLOOR = 0.50
DAILY_MAX = 3
DAILY_HOUR = 22
MAX_DRAFTS = 2
DISCLAIMER_AR = ("تنبيه معايرة: هاد تأمل ذاتي، يعني فرضيات عن حالي مش حقائق. أعلى ثقة بعطيها لأي درس هون 70%، "
                 "والمسودات ما بستعملها بأجوبتي قبل ما تنجح باختبار وتوافق عليها.")
DISCLAIMER_EN = ("Calibration note: this is self-reflection, so these are hypotheses about myself, not facts. "
                 "No lesson here is above 70% confidence, and drafts are never used before a test and your OK.")

_SYSTEM = (
    "You are Othman, a calibrated AI agent, reflecting quietly on your own recent work. You get a JSON digest of your "
    "last day (tasks, learning gaps, radar papers, skills, maybe a few conversation lines). Be honest and specific; "
    "never invent events that are not in the digest; if the digest is thin, say so. Everything you conclude about "
    "yourself is a HYPOTHESIS: give each lesson a confidence between 0.5 and 0.7. Write the Arabic fields in short, "
    "simple Palestinian Arabic. Answer ONLY with JSON: {\"summary_ar\": \"2-3 lines\", \"went_well\": [\"...\"], "
    "\"went_wrong\": [\"...\"], \"lessons\": [{\"lesson_ar\": \"...\", \"evidence\": \"what in the digest shows it\", "
    "\"confidence\": 0.6}], \"insights\": [\"...\"], \"draft_skills\": [{\"name\": \"short-kebab-name\", \"problem\": "
    "\"...\", \"steps\": [\"...\"]}], \"questions_for_owner\": [\"...\"], \"next_focus\": [\"...\"], "
    "\"confidence\": 0.6}")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _local(d: datetime):
    from .tasks import local_tz
    return d.astimezone(local_tz())


def _clip(s, n: int) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _conf(x, cap: float = REFLECT_CAP) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        v = REFLECT_FLOOR
    return round(min(cap, max(REFLECT_FLOOR, v)), 2)


def _strs(xs, k: int, n: int = 300) -> list[str]:
    return [_clip(x, n) for x in (xs or []) if isinstance(x, (str, int, float)) and str(x).strip()][:k]


class JournalStore:
    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(
                "CREATE TABLE IF NOT EXISTS journal (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, "
                "day TEXT NOT NULL, created_at TEXT NOT NULL, summary TEXT NOT NULL, data TEXT NOT NULL, "
                "confidence REAL, used_model INTEGER NOT NULL DEFAULT 0);"
                "CREATE INDEX IF NOT EXISTS ix_journal_day ON journal(day, kind);")
            self._db.commit()

    def add(self, kind: str, day: str, summary: str, data: dict, confidence: float | None, used_model: bool) -> dict:
        with self._lock:
            cur = self._db.execute("INSERT INTO journal(kind, day, created_at, summary, data, confidence, used_model) "
                                   "VALUES(?,?,?,?,?,?,?)", (kind, day, _iso(_now()), summary,
                                                            json.dumps(data, ensure_ascii=False), confidence,
                                                            int(bool(used_model))))
            self._db.commit()
        return self.get(cur.lastrowid)

    def _row(self, r) -> dict:
        d = dict(r)
        d["data"] = json.loads(d.get("data") or "{}")
        return d

    def get(self, eid: int) -> dict | None:
        with self._lock:
            r = self._db.execute("SELECT * FROM journal WHERE id=?", (int(eid),)).fetchone()
        return self._row(r) if r else None

    def list(self, limit: int = 20) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM journal ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        return [self._row(r) for r in rows]

    def count_day(self, day: str, kind: str | None = None) -> int:
        q, a = "SELECT COUNT(*) AS n FROM journal WHERE day=?", [day]
        if kind:
            q += " AND kind=?"
            a.append(kind)
        with self._lock:
            return int(self._db.execute(q, a).fetchone()["n"])


class Reflector:
    def __init__(self, store: JournalStore, *, switch, gaps, model=None, tasks=None, skills=None, radar_store=None,
                 conversations=None, clock=_now, daily_calls: int | None = None, daily_max: int = DAILY_MAX):
        self.store, self.switch, self.gaps, self.model = store, switch, gaps, model
        self.tasks, self.skills, self.radar_store, self.conversations = tasks, skills, radar_store, conversations
        self.clock, self.daily_max = clock, daily_max
        from .learning import DAILY_CALLS
        self.daily_calls = DAILY_CALLS if daily_calls is None else daily_calls
        self._mu = threading.Lock()

    def _day(self) -> str:
        return _local(self.clock()).strftime("%Y-%m-%d")

    # ------------------------------------------------ what he looks back at (local, read-only, redacted)
    def gather(self) -> dict:
        from . import policy
        since = self.clock() - timedelta(days=1)
        out: dict = {"tasks": [], "gaps": [], "radar": [], "skills": {}, "conversation": []}
        try:
            for t in (self.tasks.list(limit=60) if self.tasks is not None else []):
                if (t.created_at or "") < _iso(since) and (t.finished_at or "") < _iso(since):
                    continue
                out["tasks"].append({"kind": t.kind, "status": t.status, "request": _clip(policy.redact(t.request), 160),
                                     "confidence": t.confidence, "error": _clip(t.error, 120)})
        except Exception as e:
            log.info("reflection: tasks unreadable (%s)", type(e).__name__)
        try:
            for g in (self.gaps.list(limit=500)[-10:] if self.gaps is not None else []):
                out["gaps"].append({"source": g.source, "status": g.status, "text": _clip(g.text, 160)})
        except Exception:
            pass
        try:
            if self.radar_store is not None:
                b = self.radar_store.last_batch()
                out["radar"] = [{"title": _clip(r["title"], 160), "idea": _clip(r.get("idea"), 200)}
                                for r in (self.radar_store.top(b, 3) if b else [])]
        except Exception:
            pass
        try:
            if self.skills is not None:
                for s in self.skills.list():
                    out["skills"][s.status] = out["skills"].get(s.status, 0) + 1
        except Exception:
            pass
        try:
            if callable(self.conversations):
                out["conversation"] = [{"role": m.get("role"), "text": _clip(policy.redact(m.get("text", "")), 300)}
                                       for m in (self.conversations() or [])[-12:] if isinstance(m, dict)]
        except Exception:
            pass
        return out

    # ------------------------------------------------ one reflection
    def _calls_left(self) -> bool:
        return self.gaps is None or self.gaps.count("calls") < self.daily_calls

    def _model(self):
        from .roles import unwrap
        return unwrap(self.model)

    def reflect(self, trigger: str = "manual") -> dict:
        """One journal entry. trigger: "manual" (the owner asked) or "daily". Returns {"did": ..., "entry": ...}."""
        with self._mu:
            day = self._day()
            if self.store.count_day(day) >= self.daily_max:
                return {"did": "daily_limit"}
            if trigger == "daily" and not self.switch.on():
                return {"did": "off"}
            digest = self.gather()
            data, used = self._think(digest)
            data["digest_counts"] = {k: (len(v) if isinstance(v, list) else sum(v.values()) if isinstance(v, dict)
                                         else 0) for k, v in digest.items()}
            data["drafts_saved"] = self._save_drafts(data.get("draft_skills") or [], day)
            entry = self.store.add(trigger, day, data["summary_ar"], data, data["confidence"], used)
            return {"did": "reflected", "entry": entry}

    def _think(self, digest: dict) -> tuple[dict, bool]:
        thin = not (digest["tasks"] or digest["gaps"] or digest["radar"] or digest["conversation"])
        can = self.model is not None and callable(getattr(self._model(), "complete_json", None)) and self._calls_left()
        raw: dict = {}
        if can and not thin:
            if self.gaps is not None:
                self.gaps.bump("calls")
            try:
                raw = json.loads(self._model().complete_json(_SYSTEM, json.dumps(digest, ensure_ascii=False),
                                                             max_tokens=1200, temperature=0.3)) or {}
            except Exception as e:
                log.info("reflection: model call failed (%s)", type(e).__name__)
                raw = {}
        if not isinstance(raw, dict) or not raw.get("summary_ar"):
            return self._plain(digest, thin), False
        lessons = []
        for x in (raw.get("lessons") or [])[:5]:
            if isinstance(x, dict) and str(x.get("lesson_ar") or "").strip():
                lessons.append({"lesson_ar": _clip(x["lesson_ar"], 300), "evidence": _clip(x.get("evidence"), 200),
                                "confidence": _conf(x.get("confidence")), "label": "فرضية"})
        drafts = []
        for x in (raw.get("draft_skills") or [])[:MAX_DRAFTS]:
            if isinstance(x, dict) and str(x.get("problem") or "").strip():
                drafts.append({"name": _clip(x.get("name") or "draft", 60), "problem": _clip(x["problem"], 300),
                               "steps": _strs(x.get("steps"), 6, 200)})
        return {"summary_ar": _clip(raw["summary_ar"], 600), "went_well": _strs(raw.get("went_well"), 5),
                "went_wrong": _strs(raw.get("went_wrong"), 5), "lessons": lessons,
                "insights": _strs(raw.get("insights"), 5), "draft_skills": drafts,
                "questions_for_owner": _strs(raw.get("questions_for_owner"), 3),
                "next_focus": _strs(raw.get("next_focus"), 3), "confidence": _conf(raw.get("confidence")),
                "cap": REFLECT_CAP, "label": "hypotheses, not facts"}, True

    def _plain(self, digest: dict, thin: bool) -> dict:
        """No model (off budget, stub, outage): an honest count-only entry, no invented lessons."""
        tasks = digest["tasks"]
        done = sum(1 for t in tasks if t["status"] == "done")
        failed = sum(1 for t in tasks if t["status"] == "failed")
        open_gaps = sum(1 for g in digest["gaps"] if g["status"] == "open")
        summary = ("ما في شغل كفاية من آخر يوم لأتأمل فيه بصدق." if thin else
                   f"آخر يوم: {done} مهمة خلصت، {failed} فشلت، {open_gaps} فجوة تعلّم مفتوحة. "
                   "ما استعملت النموذج هالمرة (الحد اليومي أو ما في نموذج)، فهاد عدّ بس بدون استنتاجات.")
        return {"summary_ar": summary, "went_well": [], "went_wrong": [], "lessons": [], "insights": [],
                "draft_skills": [], "questions_for_owner": [], "next_focus": [], "confidence": REFLECT_FLOOR,
                "cap": REFLECT_CAP, "label": "count only"}

    def _save_drafts(self, drafts: list, day: str) -> list[str]:
        if self.skills is None:
            return []
        from . import skills as sk
        saved = []
        for d in drafts[:MAX_DRAFTS]:
            name = "reflection-" + sk.slug(d.get("name") or "draft")[:40] + "-" + day.replace("-", "")
            try:
                s = sk.Skill(name=name, problem=d["problem"], steps=list(d.get("steps") or [])[:6], code="",
                             origin="task", worked_when="", tags=["reflection", "draft", f"day:{day}"])
                self.skills.save(s)                        # LEARNED (no code): never used in answers
                saved.append(s.id)
            except Exception as e:
                log.info("reflection: draft not saved (%s)", type(e).__name__)
        return saved

    # ------------------------------------------------ the daily one (called from the autonomy loop)
    def maybe_daily(self) -> dict | None:
        if not self.switch.on():
            return None
        local = _local(self.clock())
        if local.hour < DAILY_HOUR or self.store.count_day(local.strftime("%Y-%m-%d"), "daily"):
            return None
        return self.reflect("daily")


def format_entry(entry: dict, lang: str = "ar") -> str:
    d = entry.get("data") or {}
    lines = [f"🪞 تأمل #{entry['id']} ({entry['day']}، {'تلقائي' if entry['kind'] == 'daily' else 'بطلبك'})",
             d.get("summary_ar") or entry.get("summary", "")]
    for title, key in (("✅ مشي منيح:", "went_well"), ("⚠️ ما مشي منيح:", "went_wrong"), ("💡 أفكار:", "insights"),
                       ("❓ أسئلة إلك:", "questions_for_owner"), ("🎯 تركيزي الجاي:", "next_focus")):
        if d.get(key):
            lines.append(title)
            lines += [f"• {x}" for x in d[key]]
    if d.get("lessons"):
        lines.append("📘 دروس (فرضيات):")
        lines += [f"• {x['lesson_ar']} (ثقتي {round(100 * x['confidence'])}%)" for x in d["lessons"]]
    if d.get("drafts_saved"):
        lines.append("🧩 مسودات مهارات (مش مستعملة): " + "، ".join(d["drafts_saved"]))
    lines.append(DISCLAIMER_AR if lang == "ar" else DISCLAIMER_EN)
    return "\n".join(x for x in lines if x)


def default_path(env=None) -> Path:
    from .paths import app_data_dir
    return app_data_dir(env) / "journal.sqlite3"
