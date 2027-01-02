"""Background tasks: Othman takes a task, finishes it in the background, and reports back.

* A persistent queue (SQLite, one JSON record per task) under Othman's data dir. Tasks survive restarts:
  a task that was `running` when the process died is retried (up to MAX_ATTEMPTS) or marked failed.
* Statuses: queued, running, done, failed, canceled. Each task keeps a short step log and a max runtime
  (checked between steps; one model call is itself bounded by HTTP timeouts).
* Kinds (Othman's own abilities only): research, analyze, inspire, summarize, extract_facts, fetch_url,
  reminder, think. Recurring or scheduled tasks use Asia/Jerusalem wall time.
* Off-limits by construction: nothing is sent to anyone but the owner, nothing is bought, nothing goes to
  the Mizan ledger, no shell commands. URL fetches are http/https only, size capped, public IPs only.
* Sync: a task created in Claude travels as a `task.put` event; only the executor (the Telegram bot on the
  box) runs tasks. Executor-owned fields carry `rev`; the owner's cancel request is sticky.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import httpx

log = logging.getLogger(__name__)

# owner's spec names: queued / in_progress / waiting_on_owner / done / canceled. "running" is stored as before
# (synced devices and old records keep working) and is shown as in_progress; "failed" stays for honest reporting.
STATUSES = ("queued", "running", "waiting_on_owner", "done", "failed", "canceled")
SPEC_NAME = {"running": "in_progress"}
TERMINAL = {"done", "failed", "canceled"}
KINDS = ("research", "analyze", "inspire", "summarize", "extract_facts", "fetch_url", "reminder", "think", "reflect")
SYSTEM_KINDS = ("radar",)            # made by Othman himself (created_by="system"); never offered to the owner or Claude
MAX_ATTEMPTS = 3
DEFAULT_MAX_RUNTIME = 600            # seconds
MAX_STEPS_KEPT = 40
MAX_REQUEST = 2000
MAX_RESULT = 6000
DAILY_CAP = 40                       # task runs started per local day (recurring runs included)
DAILY_CREATE_CAP = 30
FACTS_PER_TASK = 15
FACTS_PER_DAY = 60
FETCH_MAX_BYTES = 2_000_000
FETCH_TIMEOUT = 20.0
LOCAL_TZ_NAME = "Asia/Jerusalem"
# executor-owned fields (merged by rev); everything else is the request
EXEC_FIELDS = ("status", "steps", "result", "result_data", "confidence", "error", "attempts", "next_run_at",
               "started_at", "finished_at", "runs", "executor", "progress_sent", "notified")


def local_tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(LOCAL_TZ_NAME)
    except Exception:   # Windows without tzdata: Israel/Palestine standard time is close enough for a reminder
        return timezone(timedelta(hours=2))


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else ""


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        try:
            dt = datetime.fromisoformat(s)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None


def local_day(dt: datetime) -> str:
    return dt.astimezone(local_tz()).strftime("%Y-%m-%d")


class TaskError(RuntimeError):
    pass


class TaskCanceled(TaskError):
    pass


class TaskTimeout(TaskError):
    pass


@dataclass
class Task:
    id: str
    kind: str
    request: str
    params: dict = field(default_factory=dict)
    status: str = "queued"
    lang: str = "ar"
    created_by: str = "telegram"          # telegram | claude | cli
    created_at: str = ""
    updated_at: str = ""
    schedule: dict | None = None          # {"type": once|daily|weekly|interval, ...}
    next_run_at: str = ""
    attempts: int = 0
    runs: int = 0
    max_runtime: int = DEFAULT_MAX_RUNTIME
    voice: bool = False
    notify: bool = True                   # push the result to the owner on Telegram
    chat_id: int | None = None
    cancel_requested: bool = False
    rev: int = 0                          # bumped by the executor on every update
    executor: str = ""
    steps: list = field(default_factory=list)
    result: str = ""
    result_data: dict = field(default_factory=dict)
    confidence: float | None = None
    error: str = ""
    started_at: str = ""
    finished_at: str = ""
    progress_sent: bool = False
    notified: bool = False
    resume_note: str = ""                 # enough to pick the task up again after a restart (or why it waits)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Task":
        fields = {k: d.get(k) for k in cls.__dataclass_fields__ if k in d}
        t = cls(**{k: v for k, v in fields.items() if v is not None or k in ("schedule", "confidence", "chat_id")})
        if t.kind not in KINDS and not (t.kind in SYSTEM_KINDS and t.created_by == "system"):
            raise TaskError("unknown kind")
        if t.status not in STATUSES:
            t.status = "queued"
        t.steps = list(t.steps or [])[-MAX_STEPS_KEPT:]
        t.params = dict(t.params or {})
        t.result_data = dict(t.result_data or {})
        return t

    def step(self, msg: str) -> None:
        self.steps.append({"t": iso(utc_now()), "msg": str(msg)[:300]})
        self.steps = self.steps[-MAX_STEPS_KEPT:]

    def view(self, *, full: bool = False) -> dict:
        d = {k: getattr(self, k) for k in ("id", "kind", "request", "status", "lang", "created_by", "created_at",
                                            "updated_at", "schedule", "next_run_at", "attempts", "runs",
                                            "confidence", "error", "cancel_requested")}
        d["result"] = self.result if full else (self.result[:400] + ("…" if len(self.result) > 400 else ""))
        if full:
            d["steps"] = list(self.steps)
            d["params"] = dict(self.params)
            d["result_data"] = dict(self.result_data)
        return d


# ---------------------------------------------------------------- the store

class TaskStore:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._db = sqlite3.connect(str(self.path), check_same_thread=False)
        self._lock = threading.RLock()
        with self._lock:
            self._db.execute("CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, data TEXT NOT NULL, "
                             "status TEXT NOT NULL, next_run_at TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)")
            self._db.execute("CREATE TABLE IF NOT EXISTS counters(day TEXT NOT NULL, name TEXT NOT NULL, "
                             "n INTEGER NOT NULL, PRIMARY KEY(day, name))")
            self._db.commit()
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _save(self, t: Task) -> None:
        t.updated_at = iso(utc_now())
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO tasks(id,data,status,next_run_at,created_at) VALUES(?,?,?,?,?)",
                             (t.id, json.dumps(t.to_dict(), ensure_ascii=False), t.status, t.next_run_at or "",
                              t.created_at))
            self._db.commit()

    def save(self, t: Task) -> Task:
        self._save(t)
        return t

    def get(self, task_id: str) -> Task | None:
        tid = (task_id or "").strip().lstrip("#")
        with self._lock:
            r = self._db.execute("SELECT data FROM tasks WHERE id=?", (tid,)).fetchone()
            if r is None and len(tid) >= 3:   # allow a unique prefix
                rows = self._db.execute("SELECT data FROM tasks WHERE id LIKE ?", (tid + "%",)).fetchall()
                r = rows[0] if len(rows) == 1 else None
        return Task.from_dict(json.loads(r[0])) if r else None

    def list(self, *, status: str | None = None, limit: int = 20) -> list[Task]:
        with self._lock:
            if status:
                rows = self._db.execute("SELECT data FROM tasks WHERE status=? ORDER BY created_at DESC, rowid DESC LIMIT ?",
                                        (status, int(limit))).fetchall()
            else:
                rows = self._db.execute("SELECT data FROM tasks ORDER BY created_at DESC, rowid DESC LIMIT ?",
                                        (int(limit),)).fetchall()
        return [Task.from_dict(json.loads(r[0])) for r in rows]

    def count(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])

    def bump(self, name: str, n: int = 1, *, now: datetime | None = None) -> int:
        day = local_day(now or utc_now())
        with self._lock:
            self._db.execute("INSERT INTO counters(day,name,n) VALUES(?,?,?) ON CONFLICT(day,name) DO UPDATE SET n=n+?",
                             (day, name, n, n))
            self._db.commit()
            return int(self._db.execute("SELECT n FROM counters WHERE day=? AND name=?", (day, name)).fetchone()[0])

    def counter(self, name: str, *, now: datetime | None = None) -> int:
        day = local_day(now or utc_now())
        with self._lock:
            r = self._db.execute("SELECT n FROM counters WHERE day=? AND name=?", (day, name)).fetchone()
        return int(r[0]) if r else 0

    def add(self, kind: str, request: str, *, params: dict | None = None, lang: str = "ar",
            created_by: str = "telegram", schedule: dict | None = None, voice: bool = False,
            notify: bool = True, chat_id: int | None = None, max_runtime: int = DEFAULT_MAX_RUNTIME,
            now: datetime | None = None, daily_cap: int = DAILY_CREATE_CAP, task_id: str = "") -> Task:
        from .notes import refuse_secrets
        if kind not in KINDS and not (kind in SYSTEM_KINDS and created_by == "system"):
            raise TaskError("unknown kind")
        request = refuse_secrets((request or "").strip())[:MAX_REQUEST]
        if len(request) < 2:
            raise TaskError("empty request")
        now = now or utc_now()
        if self.counter("created", now=now) >= daily_cap:
            raise TaskError("daily_cap")
        first = next_run(schedule, now) if schedule else now
        if schedule and first is None:
            raise TaskError("bad schedule")
        t = Task(id=task_id or new_task_id(), kind=kind, request=request, params=dict(params or {}), lang=lang,
                 created_by=created_by, created_at=iso(now), schedule=schedule or None, next_run_at=iso(first),
                 voice=bool(voice), notify=bool(notify), chat_id=chat_id,
                 max_runtime=max(30, min(int(max_runtime or DEFAULT_MAX_RUNTIME), 1800)))
        t.step("created" + (f" (scheduled {describe_schedule(schedule, lang)})" if schedule else ""))
        self._save(t)
        self.bump("created", now=now)
        return t

    def request_cancel(self, task_id: str) -> Task:
        t = self.get(task_id)
        if t is None:
            raise TaskError("unknown task")
        if t.status in TERMINAL and not t.schedule:
            return t
        t.cancel_requested = True
        t.step("cancel requested")
        self._save(t)
        return t

    def claim_next(self, executor: str, *, now: datetime | None = None) -> Task | None:
        """Atomically move the oldest due queued task to running."""
        now = now or utc_now()
        with self._lock:
            rows = self._db.execute("SELECT data FROM tasks WHERE status='queued' AND next_run_at<=? "
                                    "ORDER BY next_run_at, created_at LIMIT 20", (iso(now),)).fetchall()
            for r in rows:
                t = Task.from_dict(json.loads(r[0]))
                if t.cancel_requested:
                    continue
                t.status, t.executor, t.started_at = "running", executor, iso(now)
                t.attempts += 1
                t.rev += 1
                t.progress_sent = False
                t.step(f"started (attempt {t.attempts})")
                self._save(t)
                return t
        return None

    def recover(self, executor: str) -> list[Task]:
        """After a crash or restart: running -> queued (retry) or failed."""
        out = []
        for t in self.list(status="running", limit=200):
            t.rev += 1
            if t.attempts >= MAX_ATTEMPTS:
                t.status, t.error, t.finished_at = "failed", "stopped by a restart too many times", iso(utc_now())
                t.step("failed after restarts")
            else:
                t.status, t.next_run_at = "queued", iso(utc_now())
                last = str(t.steps[-1].get("msg", "")) if t.steps and isinstance(t.steps[-1], dict) else ""
                t.resume_note = f"resumed after a restart (attempt {t.attempts}); last step: {last}"[:500]
                t.step("resumed after a restart")
            t.executor = executor
            self._save(t)
            out.append(t)
        return out

    def wait_on_owner(self, task_id: str, why: str) -> Task:
        """Park a task until the owner answers. The worker never claims it and a restart never resumes it."""
        t = self.get(task_id)
        if t is None:
            raise TaskError("unknown task")
        if t.status in TERMINAL:
            return t
        t.status, t.resume_note = "waiting_on_owner", str(why)[:500]
        t.rev += 1
        t.step("waiting on the owner: " + str(why)[:200])
        self._save(t)
        return t

    def release(self, task_id: str, note: str = "") -> Task:
        """The owner answered: the task goes back to the queue, with what it needs to continue."""
        t = self.get(task_id)
        if t is None:
            raise TaskError("unknown task")
        if t.status != "waiting_on_owner":
            return t
        t.status, t.next_run_at = "queued", iso(utc_now())
        if note:
            t.resume_note = str(note)[:500]
        t.rev += 1
        t.step("owner answered; back in the queue")
        self._save(t)
        return t

    def open_tasks(self) -> list[Task]:
        """Everything not finished: what a restart has to look at."""
        return [t for t in self.list(limit=500) if t.status not in TERMINAL]

    def merge_remote(self, data: dict) -> Task | None:
        """Apply a synced copy: request fields from a new task, executor fields by rev, cancel is sticky."""
        try:
            remote = Task.from_dict(data)
        except (TaskError, TypeError, ValueError):
            return None
        local = self.get(remote.id)
        if local is None:
            self._save_raw(remote)
            return remote
        merged = local
        if remote.rev > local.rev:
            for k in EXEC_FIELDS:
                setattr(merged, k, getattr(remote, k))
            merged.rev = remote.rev
        merged.cancel_requested = bool(local.cancel_requested or remote.cancel_requested)
        self._save_raw(merged)
        return merged

    def _save_raw(self, t: Task) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO tasks(id,data,status,next_run_at,created_at) VALUES(?,?,?,?,?)",
                             (t.id, json.dumps(t.to_dict(), ensure_ascii=False), t.status, t.next_run_at or "",
                              t.created_at))
            self._db.commit()


def new_task_id() -> str:
    return "t" + secrets.token_hex(3)


# ---------------------------------------------------------------- schedules (Asia/Jerusalem)

_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
_WEEKDAYS = {"الاثنين": 0, "الإثنين": 0, "التنين": 0, "الثلاثاء": 1, "التلاتا": 1, "الأربعاء": 2, "الاربعاء": 2,
             "الخميس": 3, "الجمعة": 4, "الجمعه": 4, "السبت": 5, "الأحد": 6, "الاحد": 6,
             "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6}


def _hm(h: int, m: int, ampm: str = "") -> tuple[int, int]:
    a = (ampm or "").lower()
    if a in ("pm", "مساء", "المسا", "بالليل", "العصر", "الظهر") and h < 12:
        h += 12
    if a in ("am", "صباحا", "الصبح", "صباحاً") and h == 12:
        h = 0
    return max(0, min(h, 23)), max(0, min(m, 59))


_TIME = r"(?:الساعة|الساعه|ساعة|at)?\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm|صباحا|صباحاً|الصبح|مساء|المسا|بالليل|العصر|الظهر)?"


def parse_schedule(text: str, *, now: datetime | None = None) -> dict | None:
    """Heuristic schedule parser for common Arabic/English phrasings. None = run now."""
    s = (text or "").translate(_AR_DIGITS)
    low = s.lower()
    now = now or utc_now()
    m = re.search(r"(?:بعد|in)\s+(\d{1,4})\s*(دقيقة|دقايق|دقائق|دقيقه|minutes?|mins?|ساعة|ساعات|ساعه|hours?)", low)
    if m:
        n = int(m.group(1))
        mins = n * 60 if m.group(2).startswith(("ساع", "hour")) else n
        return {"type": "once", "at": iso(now + timedelta(minutes=mins))}
    m = re.search(r"(?:كل|every)\s+(\d{1,3})\s*(دقيقة|دقايق|دقائق|minutes?|mins?|ساعة|ساعات|hours?)", low)
    if m:
        n = int(m.group(1))
        mins = n * 60 if m.group(2).startswith(("ساع", "hour")) else n
        return {"type": "interval", "every_minutes": max(15, mins)}
    tm = re.search(_TIME, low) if re.search(r"(الساعة|الساعه|ساعة|\bat\b|\d{1,2}:\d{2})", low) else None
    h, mi = _hm(int(tm.group(1)), int(tm.group(2) or 0), tm.group(3) or "") if tm else (9, 0)
    if re.search(r"(كل يوم|يومياً|يوميا|every day|daily|each day|كل صباح|كل صبح)", low):
        return {"type": "daily", "time": f"{h:02d}:{mi:02d}"}
    for name, wd in _WEEKDAYS.items():
        if re.search(rf"(?:كل|every)\s+{name}", low):
            return {"type": "weekly", "weekday": wd, "time": f"{h:02d}:{mi:02d}"}
    if re.search(r"(بكرا|بكرة|غدا|غداً|tomorrow)", low):
        d = now.astimezone(local_tz()) + timedelta(days=1)
        at = d.replace(hour=h, minute=mi, second=0, microsecond=0)
        return {"type": "once", "at": iso(at)}
    if tm and re.search(r"(اليوم|today|الساعة|الساعه|\bat\b)", low):
        d = now.astimezone(local_tz())
        at = d.replace(hour=h, minute=mi, second=0, microsecond=0)
        if at <= d:
            at += timedelta(days=1)
        return {"type": "once", "at": iso(at)}
    return None


def normalize_schedule(sch, *, now: datetime | None = None) -> dict | None:
    """Validate a schedule from the model or a tool argument."""
    if not sch:
        return None
    if isinstance(sch, str):
        return parse_schedule(sch, now=now)
    if not isinstance(sch, dict):
        return None
    typ = str(sch.get("type") or "").lower()
    now = now or utc_now()
    try:
        if typ == "once":
            at = sch.get("at") or ""
            dt = parse_iso(at)
            if dt is None and re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", str(at)):
                dt = datetime.fromisoformat(str(at)[:16]).replace(tzinfo=local_tz())
            if dt is None and sch.get("in_minutes"):
                dt = now + timedelta(minutes=int(sch["in_minutes"]))
            return {"type": "once", "at": iso(dt)} if dt else None
        if typ in ("daily", "weekly"):
            hh, mm = (str(sch.get("time") or "09:00") + ":00").split(":")[:2]
            out = {"type": typ, "time": f"{int(hh) % 24:02d}:{int(mm) % 60:02d}"}
            if typ == "weekly":
                out["weekday"] = int(sch.get("weekday", 0)) % 7
            return out
        if typ == "interval":
            return {"type": "interval", "every_minutes": max(15, min(int(sch.get("every_minutes") or 60), 7 * 1440))}
    except (TypeError, ValueError):
        return None
    return None


def next_run(sch: dict | None, after: datetime) -> datetime | None:
    """The next run time strictly after `after` (or at `at` for once)."""
    if not sch:
        return after
    tz = local_tz()
    typ = sch.get("type")
    if typ == "once":
        return parse_iso(sch.get("at"))
    if typ == "interval":
        return after + timedelta(minutes=int(sch.get("every_minutes") or 60))
    hh, mm = (sch.get("time") or "09:00").split(":")
    loc = after.astimezone(tz)
    cand = loc.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
    if typ == "daily":
        if cand <= loc:
            cand += timedelta(days=1)
        return cand.astimezone(timezone.utc)
    if typ == "weekly":
        wd = int(sch.get("weekday", 0))
        days = (wd - loc.weekday()) % 7
        cand = cand + timedelta(days=days)
        if cand <= loc:
            cand += timedelta(days=7)
        return cand.astimezone(timezone.utc)
    return None


_AR_WD = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]
_EN_WD = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def describe_schedule(sch: dict | None, lang: str = "ar") -> str:
    if not sch:
        return "هلأ" if lang == "ar" else "now"
    typ = sch.get("type")
    if typ == "once":
        dt = parse_iso(sch.get("at"))
        s = dt.astimezone(local_tz()).strftime("%Y-%m-%d %H:%M") if dt else "?"
        return (f"مرة وحدة {s} بتوقيت القدس" if lang == "ar" else f"once at {s} Jerusalem time")
    if typ == "daily":
        return (f"كل يوم الساعة {sch.get('time')} بتوقيت القدس" if lang == "ar"
                else f"every day at {sch.get('time')} Jerusalem time")
    if typ == "weekly":
        wd = int(sch.get("weekday", 0))
        return (f"كل {_AR_WD[wd]} الساعة {sch.get('time')} بتوقيت القدس" if lang == "ar"
                else f"every {_EN_WD[wd]} at {sch.get('time')} Jerusalem time")
    if typ == "interval":
        n = int(sch.get("every_minutes") or 60)
        return (f"كل {n} دقيقة" if lang == "ar" else f"every {n} minutes")
    return "?"


# ---------------------------------------------------------------- understanding a request

PLAN_PROMPT = (
    "You turn the owner's task request for Othman (a calibrated research assistant) into JSON. "
    "Allowed kinds: research (answer a question deeply from the local library and remembered facts), "
    "think (a hard strategic or analytic question that needs deep step-by-step reasoning), "
    "reflect (contemplation: an open-ended, creative or meaning question that needs original insight), "
    "analyze (break a topic into points), inspire (ideas, not facts), summarize (summarize ONE named source/book/paper), "
    "extract_facts (pull key facts from ONE named source into memory), fetch_url (download a public web page the owner "
    "gave and add it to the library), reminder (remind the owner of something at a time). "
    "Othman cannot message anyone else, buy anything, run shell commands, or submit anything to any ledger: if the request "
    "asks for that, use kind=refuse. "
    'Reply with ONLY JSON: {"kind":"...","topic":"<the question/topic/reminder text, in the owner\'s language>",'
    '"source":"<source title, arXiv id or id, if any>","url":"<url if any>",'
    '"schedule":null or {"type":"once","at":"YYYY-MM-DDTHH:MM"} (Jerusalem local time) or '
    '{"type":"daily","time":"HH:MM"} or {"type":"weekly","weekday":0-6 (0=Monday),"time":"HH:MM"} or '
    '{"type":"interval","every_minutes":N}}. The current Jerusalem local time is given.'
)

_URL = re.compile(r"https?://[^\s<>\"'»«]+", re.I)


def heuristic_plan(text: str) -> dict:
    s = (text or "").strip()
    low = s.lower()
    url = (_URL.search(s) or [None])[0] if _URL.search(s) else ""
    kind = "research"
    if re.search(r"(ذكرني|ذكّرني|فكرني|فكّرني|remind me|تذكير)", low):
        kind = "reminder"
    elif url:
        kind = "fetch_url"
    elif re.search(r"(استخرج|extract).*(معلومات|حقائق|facts)", low):
        kind = "extract_facts"
    elif re.search(r"(لخص|لخّص|ملخص|تلخيص|summari[sz]e|summary)", low):
        kind = "summarize"
    elif re.search(r"(حلل|حلّل|تحليل|analy[sz]e)", low):
        kind = "analyze"
    elif re.search(r"(أفكار|افكار|اقتراحات|ideas|brainstorm|inspire)", low):
        kind = "inspire"
    elif re.search(r"(تأمل|تامل|reflect|contemplate)", low):
        kind = "reflect"
    elif re.search(r"(فكّر|فكر بعمق|think deeply|استراتيجي|strategy)", low):
        kind = "think"
    return {"kind": kind, "topic": s, "source": "", "url": url or "", "schedule": None}


def plan_task(model, text: str, *, now: datetime | None = None) -> dict:
    """{kind, topic, source, url, schedule} from a free-form request. Heuristic first-aid if the model fails."""
    now = now or utc_now()
    plan = heuristic_plan(text)
    sched_h = parse_schedule(text, now=now)
    fn = getattr(model, "complete_json", None)
    if fn is not None:
        try:
            raw = fn(PLAN_PROMPT, f"Jerusalem local time now: {now.astimezone(local_tz()).strftime('%Y-%m-%d %H:%M %A')}\n"
                                  f"Request: {text[:MAX_REQUEST]}", max_tokens=400, temperature=0)
            obj = json.loads(re.search(r"\{.*\}", raw or "", re.S).group(0))
            kind = str(obj.get("kind") or "").strip()
            if kind == "refuse" or kind in KINDS:
                plan["kind"] = kind
            for k in ("topic", "source", "url"):
                if isinstance(obj.get(k), str) and obj[k].strip():
                    plan[k] = obj[k].strip()[:MAX_REQUEST]
            sch = normalize_schedule(obj.get("schedule"), now=now)
            plan["schedule"] = sch
        except Exception as e:
            log.info("task planner fell back to heuristics (%s)", type(e).__name__)
    if plan.get("schedule") is None and sched_h is not None:
        plan["schedule"] = sched_h
    if plan["kind"] == "reminder" and plan.get("schedule") is None:
        plan["schedule"] = sched_h
    if plan["kind"] == "fetch_url" and not plan.get("url"):
        m = _URL.search(text or "")
        plan["url"] = m.group(0) if m else ""
    return plan


# ---------------------------------------------------------------- safe public fetch

class FetchRefused(TaskError):
    pass


def _public_host(host: str) -> None:
    from . import site_review as _sr
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        raise FetchRefused("no host")
    try:
        _sr.resolve_public_ips(h, 443)
    except _sr.SiteReviewError as e:
        raise FetchRefused(str(e)) from None


def safe_fetch(url: str, *, max_bytes: int = FETCH_MAX_BYTES, timeout: float = FETCH_TIMEOUT,
               transport: httpx.BaseTransport | None = None, resolve: Callable[[str], None] = _public_host
               ) -> tuple[bytes, str, str]:
    """GET a public http(s) URL. Returns (body, content_type, final_url). Redirects re-checked; size capped.

    In production (transport is None), uses site_review's IP-pinned fetcher to eliminate DNS-rebinding TOCTOU.
    """
    from . import site_review as _sr
    if transport is None and resolve is _public_host:
        try:
            status, ctype, body = _sr.default_fetch(url, method="GET", timeout=timeout, max_bytes=max_bytes, max_redirects=4)
        except _sr.SiteReviewError as e:
            raise FetchRefused(str(e)) from None
        if status != 200:
            raise FetchRefused(f"http {status}")
        if len(body) > max_bytes:
            raise FetchRefused("too large")
        return body, ctype.split(";", 1)[0].strip().lower(), url

    for _ in range(4):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            raise FetchRefused("only http and https")
        if parts.username or parts.password or "@" in (parts.netloc or ""):
            raise FetchRefused("credentials in url")
        if parts.port not in (None, 80, 443):
            raise FetchRefused("unusual port")
        resolve(parts.hostname or "")
        with httpx.Client(timeout=httpx.Timeout(timeout, connect=10.0), follow_redirects=False,
                          transport=transport, headers={"User-Agent": "Othman/1.0 (personal research assistant)"}) as c:
            with c.stream("GET", url) as r:
                if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                    url = str(httpx.URL(url).join(r.headers["location"]))
                    continue
                if r.status_code != 200:
                    raise FetchRefused(f"http {r.status_code}")
                ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
                body = b""
                for chunk in r.iter_bytes():
                    body += chunk
                    if len(body) > max_bytes:
                        raise FetchRefused("too large")
                return body, ctype, url
    raise FetchRefused("too many redirects")


# ---------------------------------------------------------------- formatting

def pct(x) -> str:
    return f"{round(100 * float(x))}%"


T = {
    "ar": {"ack": "تمام ✅ {when}",
           "ack_now": "بشتغل عليها وبرجعلك.", "ack_sched": "موعدها: {when}.",
           "progress": "⏳ لسا شغّال على المهمة #{id}: {step}",
           "done": "", "failed": "ما قدرت أخلّصها هالمرة 🙏 جرّب كمان مرة بعد شوي.",
           "canceled": "تمام، لغيتها 👍", "reminder": "⏰ تذكير: {text}",
           "none": "ما في مهام لسا. ابعت مثلاً:\n/task ابحث بالمكتبة: شو الفرق بين ReAct و Toolformer؟",
           "unknown": "ما لقيت مهمة بهالرقم.", "need": "شو المهمة؟ مثلاً: /task لخّصلي ورقة MemGPT",
           "refuse": "هاي المهمة برّا اللي بقدر أعمله: ما ببعت لحدا غيرك، ما بشتري، وما بشغّل أوامر.",
           "cap": "وصلنا حد المهام لليوم. جرّب بكرا.", "bad": "ما قدرت أسجّل المهمة: {why}",
           "next": "الجاي: {when}", "kinds": {"research": "بحث", "analyze": "تحليل", "inspire": "أفكار",
                                               "summarize": "تلخيص", "extract_facts": "استخراج معلومات",
                                               "fetch_url": "جلب رابط", "reminder": "تذكير", "think": "تفكير عميق",
                                               "reflect": "تأمل", "radar": "رادار الذكاء الاصطناعي"},
           "status": {"queued": "بالدور", "running": "شغّال", "waiting_on_owner": "بستنى ردّك", "done": "خلصت",
                      "failed": "فشلت", "canceled": "ملغاة"}},
    "en": {"ack": "Done ✅ {when}",
           "ack_now": "I'm on it and I'll get back to you.", "ack_sched": "Scheduled: {when}.",
           "progress": "⏳ Still working on task #{id}: {step}",
           "done": "", "failed": "I couldn't finish it this time 🙏 Try again in a bit.",
           "canceled": "Okay, canceled 👍", "reminder": "⏰ Reminder: {text}",
           "none": "No tasks yet. Try:\n/task research from the library: how do ReAct and Toolformer differ?",
           "unknown": "No task with that id.", "need": "What's the task? e.g. /task summarize the MemGPT paper",
           "refuse": "That's outside what I can do: I don't message anyone but you, buy things, or run commands.",
           "cap": "Today's task limit is reached. Try again tomorrow.", "bad": "Couldn't save the task: {why}",
           "next": "Next: {when}", "kinds": {k: k.replace("_", " ") for k in KINDS + SYSTEM_KINDS},
           "status": {s: SPEC_NAME.get(s, s) for s in STATUSES}},
}


def kind_label(kind: str, lang: str) -> str:
    return T[lang]["kinds"].get(kind, kind)


def format_task_line(t: Task, lang: str) -> str:
    st = T[lang]["status"].get(t.status, t.status)
    when = ""
    if t.schedule and t.status == "queued":
        when = " · " + describe_schedule(t.schedule, lang)
    from .wording import shorten
    req = shorten(t.request, 60)
    return f"#{t.id} · {kind_label(t.kind, lang)} · {st}{when}\n   {req}"


def format_task_list(tasks: list[Task], lang: str) -> str:
    if not tasks:
        return T[lang]["none"]
    head = "مهامك:" if lang == "ar" else "Your tasks:"
    return head + "\n" + "\n".join(format_task_line(t, lang) for t in tasks)


def format_task_status(t: Task, lang: str) -> str:
    lines = [format_task_line(t, lang)]
    if t.schedule:
        lines.append(("الموعد: " if lang == "ar" else "Schedule: ") + describe_schedule(t.schedule, lang))
    if t.status == "queued" and t.next_run_at:
        dt = parse_iso(t.next_run_at)
        if dt:
            lines.append(T[lang]["next"].format(when=dt.astimezone(local_tz()).strftime("%Y-%m-%d %H:%M")))
    if t.steps:
        lines.append(("آخر الخطوات:" if lang == "ar" else "Recent steps:"))
        for s in t.steps[-5:]:
            dt = parse_iso(s.get("t"))
            hm = dt.astimezone(local_tz()).strftime("%H:%M") if dt else ""
            lines.append(f"  {hm} {s.get('msg')}")
    if t.resume_note:
        lines.append(("ملاحظة الاستئناف: " if lang == "ar" else "Resume note: ") + t.resume_note)
    if t.error:
        lines.append(("الخطأ: " if lang == "ar" else "Error: ") + t.error)
    if t.result:
        lines.append("")
        lines.append(t.result)
    return "\n".join(lines)
