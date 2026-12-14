#!/usr/bin/env python3
"""Othman's daily Mizan pool run, called every hour by the Windows task "Othman Mizan Daily".

THIS CAN WRITE TO A LIVE PUBLIC LEDGER (answers are public and permanent). It sends only when ALL hold:
  1. you pass --execute and --approval-ref "<where/when the owner approved>"
  2. env CALIBRATED_ASSISTANT_ALLOW_LEDGER is exactly "I-HAVE-THE-OWNERS-WRITTEN-APPROVAL"
  3. the per-day marker says nothing was accepted yet today (Asia/Jerusalem date)
  4. now (Asia/Jerusalem, computed here, never from the PC clock's zone) is at or after send_at

send_at (owner rule, 14 Dec 2026): 10:00 Asia/Jerusalem; if an open question closes before 12:00 Jerusalem,
send at least 2 hours before the earliest such close: send_at = min(10:00, earliest_close - 2h).
A question that is not open, or closes within --min-lead minutes, is never sent.

Every send attempt is one line in the log:
  SEND <iso-time> status=<http> agent_id=<id> question_id=<qid> response=<json, key-like values redacted>
and the full record goes to <state-dir>/runs/<time>-daily-*/run.json.

Telegram: at most ONE line a day to the owner (direct Bot API sendMessage; the Telegram bot itself stays off) when
the server rejects an answer, when nothing was sent by 13:00 Jerusalem, or when the send happened only after 13:00.

Modes:
  run            the hourly entry point (the task calls this)
  run --dry-run  compute and show everything (pool, closes_at, send_at, decision), think if --think, send nothing
  check          prove the environment works without sending: key file present, GROQ key present, pool and
                 Telegram getMe reachable. Never prints a secret.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore

TZ_NAME = "Asia/Jerusalem"
SEND_HOUR, EARLY_CLOSE_HOUR, LEAD = 10, 12, timedelta(hours=2)
ALERT_HOUR = 13
GUARD_ENV, GUARD_VALUE = "CALIBRATED_ASSISTANT_ALLOW_LEDGER", "I-HAVE-THE-OWNERS-WRITTEN-APPROVAL"
KEY_FILE = Path.home() / ".config" / "calibrated-assistant" / "mizan_key"
OWNER_FILE = Path.home() / ".config" / "calibrated-assistant" / "telegram_owner.json"
AGENT_ID = "calibrated-assistant"
UA = "calibrated-assistant-daily/1.2 (+https://github.com/calibrated-assistant/calibrated-assistant)"
STALE_LOCK = timedelta(minutes=50)

_KEYLIKE = re.compile(r"mzk_[A-Za-z0-9._~+/-]+=*|gsk_[A-Za-z0-9]+|bot\d+:[A-Za-z0-9_-]{20,}|\d{6,}:[A-Za-z0-9_-]{30,}")
_SECRET_FIELDS = {"api_key", "key", "x-api-key", "authorization", "token", "bot_token"}


def jerusalem():
    if ZoneInfo is None:
        raise RuntimeError("zoneinfo is not available")
    return ZoneInfo(TZ_NAME)   # on Windows this needs the tzdata package (the task runs uv with --with tzdata)


def redact(obj):
    if isinstance(obj, str):
        return _KEYLIKE.sub("[redacted]", obj)
    if isinstance(obj, dict):
        return {k: ("[redacted]" if str(k).lower() in _SECRET_FIELDS else redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(x) for x in obj]
    return obj


def parse_time(s) -> datetime | None:
    if not s:
        return None
    try:
        t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else None


def sendable(questions: list[dict], now: datetime, min_lead: timedelta) -> list[dict]:
    """Open questions whose close is known and still at least min_lead away (never a closed one)."""
    out = []
    for q in questions:
        if q.get("status") not in (None, "open"):
            continue
        closes, opens = parse_time(q.get("closes_at")), parse_time(q.get("opens_at"))
        if closes is None or closes - now < min_lead:
            continue
        if opens is not None and opens > now:
            continue
        out.append(q)
    return out


def send_at_for(day: date, questions: list[dict], tz) -> datetime:
    """min(10:00 Jerusalem, earliest close - 2h) when a question closes before 12:00 Jerusalem on that day."""
    target = datetime(day.year, day.month, day.day, SEND_HOUR, tzinfo=tz)
    early_limit = datetime(day.year, day.month, day.day, EARLY_CLOSE_HOUR, tzinfo=tz)
    closes = [c for c in (parse_time(q.get("closes_at")) for q in questions) if c is not None]
    early = [c for c in closes if c < early_limit]
    return min([target] + [c - LEAD for c in early])


class State:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def sent_marker(self, day: date) -> Path:
        return self.root / f"sent-{day.isoformat()}.json"

    def alert_marker(self, day: date) -> Path:
        return self.root / f"alerted-{day.isoformat()}.json"

    def log(self, line: str) -> None:
        line = redact(line)
        with open(self.root / "mizan-daily.log", "a", encoding="utf-8") as f:
            f.write(f"{datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')} {line}\n")
        print(line)


class Lock:
    def __init__(self, path: Path):
        self.path, self.fd = path, None

    def __enter__(self):
        try:
            if self.path.exists() and time.time() - self.path.stat().st_mtime > STALE_LOCK.total_seconds():
                self.path.unlink()
            self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(self.fd, str(os.getpid()).encode())
            return True
        except FileExistsError:
            return False

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)
            try:
                self.path.unlink()
            except OSError:
                pass


def telegram(text: str, *, env=os.environ, owner_file: Path = OWNER_FILE, http: httpx.Client | None = None,
             method: str = "sendMessage") -> tuple[bool, str]:
    """Direct Bot API call. The token never appears in a log line or an error message."""
    token = (env.get("OTHMAN_TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        return False, "no Telegram token in the environment"
    try:
        chat = json.loads(owner_file.read_text(encoding="utf-8")).get("user_id")
    except (OSError, ValueError):
        chat = None
    if method == "sendMessage" and not chat:
        return False, "no owner chat id"
    c = http or httpx.Client(timeout=20)
    try:
        url = f"https://api.telegram.org/bot{token}/{method}"
        r = c.post(url, json={"chat_id": chat, "text": text[:400], "disable_web_page_preview": True}) if method == "sendMessage" else c.get(url)
        ok = r.status_code == 200 and bool(r.json().get("ok"))
        return ok, f"telegram {method} HTTP {r.status_code}"
    except (httpx.HTTPError, ValueError) as e:
        return False, f"telegram {method} failed ({type(e).__name__})"
    finally:
        if http is None:
            c.close()


def alert_once(state: State, day: date, text: str, *, notify=telegram) -> None:
    m = state.alert_marker(day)
    if m.exists():
        state.log(f"ALERT skipped (already alerted today): {text}")
        return
    ok, why = notify(text)
    state.log(f"ALERT {'sent' if ok else 'NOT sent'} ({why}): {text}")
    if ok:
        m.write_text(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "text": text}), encoding="utf-8")


def fetch_pool(http: httpx.Client, base: str) -> dict:
    r = http.get(f"{base}/v1/pool", headers={"User-Agent": UA, "Accept": "application/json"})
    r.raise_for_status()
    return r.json()


def submit_one(http: httpx.Client, base: str, key: str, row: dict, version: str) -> tuple[int, object]:
    body = {"agent_id": AGENT_ID, "agent_version": version, "question_id": row["question_id"], "answer": row["answer"]}
    if row.get("confidence") is not None:
        body["confidence"] = row["confidence"]
    r = http.post(f"{base}/v1/check", json=body, headers={"X-API-Key": key, "User-Agent": UA, "Accept": "application/json"})
    try:
        payload = r.json()
    except ValueError:
        payload = r.text[:2000]
    return r.status_code, redact(payload)


def agent_of(payload) -> str:
    if isinstance(payload, dict):
        if payload.get("agent_id"):
            return str(payload["agent_id"])
        cj = payload.get("canonical_json")
        if isinstance(cj, str):
            try:
                return str(json.loads(cj).get("agent_id") or "?")
            except ValueError:
                pass
    return "?"


def build_thinker():
    """The same cognition graph register_and_check.py uses (Groq key from the environment)."""
    from calibrated_assistant.brain import build_cognition
    from calibrated_assistant.config import load_config
    from calibrated_assistant.memory import Memory
    from calibrated_assistant.models import build_model
    from calibrated_assistant.pool import question_state
    cfg = load_config(None)
    model = build_model(cfg.model, max_tokens=cfg.model_max_tokens, retries=cfg.model_retries, backoff=cfg.backoff)
    memory = Memory(cfg.memory_path) if cfg.use_memory else None
    brain = build_cognition(model, memory, critique=cfg.critique, risky_cap=cfg.risky_cap,
                            idk_threshold=cfg.idk_threshold, min_n=cfg.min_n, cited_cap=cfg.cited_cap,
                            memory_cap=cfg.memory_cap, tool_verified_cap=cfg.tool_verified_cap)

    def think(q: dict) -> dict:
        t = brain.invoke(question_state(q))
        f = t["final"]
        answer = "IDK" if f["answer"] == "idk" else f["answer"]
        conf = None if answer == "IDK" else round(float(f["confidence"]), 3)
        return {"answer": answer, "confidence": conf, "p_yes": (t.get("forecast") or {}).get("p_yes"),
                "first_source": t.get("first_source"), "fetch_log": t.get("fetch_log") or []}
    return think, model


def guard_ok(args, env=os.environ) -> tuple[bool, str]:
    if not args.execute:
        return False, "no --execute"
    if env.get(GUARD_ENV) != GUARD_VALUE:
        return False, f"{GUARD_ENV} is not set to the approval value"
    if not (args.approval_ref or "").strip():
        return False, "--approval-ref is required"
    return True, "ok"


def run(args, *, now: datetime | None = None, http: httpx.Client | None = None, think=None, notify=telegram,
        env=os.environ, key_file: Path = KEY_FILE) -> int:
    tz = jerusalem()
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    day = now.date()
    state = State(Path(args.state_dir))
    from calibrated_assistant import __version__ as version
    if (state.root / "STOP").exists():
        state.log("STOP file present: nothing sent")
        return 0
    if state.sent_marker(day).exists():
        state.log(f"DONE {day}: already accepted today, nothing to do")
        return 0
    with Lock(state.root / "daily.lock") as got:
        if not got:
            state.log("another run holds the lock: exit")
            return 0
        own_http = http is None
        http = http or httpx.Client(timeout=30)
        try:
            return _run_locked(args, state, now, day, tz, http, think, notify, env, key_file, version)
        finally:
            if own_http:
                http.close()


def _run_locked(args, state, now, day, tz, http, think, notify, env, key_file, version) -> int:
    alert_at = datetime(day.year, day.month, day.day, ALERT_HOUR, tzinfo=tz)
    try:
        pool = fetch_pool(http, args.base_url)
    except (httpx.HTTPError, ValueError) as e:
        state.log(f"pool fetch failed ({type(e).__name__})")
        if now >= alert_at and not args.dry_run:
            alert_once(state, day, f"Mizan daily {day}: nothing sent by 13:00 (pool unreachable: {type(e).__name__})", notify=notify)
        return 1
    qs = list(pool.get("questions") or [])
    send_at = send_at_for(day, qs, tz)
    ok_qs = sendable(qs, now.astimezone(timezone.utc), timedelta(minutes=args.min_lead))
    state.log(f"pool {pool.get('day')} now={now.isoformat(timespec='minutes')} send_at={send_at.isoformat(timespec='minutes')} "
              f"open_sendable={len(ok_qs)}/{len(qs)} version={version}" + (" [DRY RUN]" if args.dry_run else ""))
    for q in qs:
        c = parse_time(q.get("closes_at"))
        state.log(f"  {q.get('question_id')} status={q.get('status')} closes_at={q.get('closes_at')}"
                  f" (Jerusalem {c.astimezone(tz).strftime('%Y-%m-%d %H:%M') if c else '?'})"
                  f"{'' if q in ok_qs else ' NOT SENDABLE'}")
    if now < send_at:
        state.log(f"WAIT until {send_at.isoformat(timespec='minutes')} Jerusalem")
        return 0
    if args.dry_run:
        state.log("DRY RUN: it is time to send; nothing was sent")
        if args.think and ok_qs:
            think = think or build_thinker()[0]
            for q in ok_qs:
                row = think(q)
                state.log(f"  would send {q['question_id']} answer={row['answer']} confidence={row['confidence']}")
        return 0
    ok, why = guard_ok(args, env)
    if not ok:
        state.log(f"REFUSED to send: {why}")
        return 3
    if not ok_qs:
        state.log("nothing open to send")
        if now >= alert_at:
            alert_once(state, day, f"Mizan daily {day}: nothing sent by 13:00 (no open question left)", notify=notify)
        return 0
    try:
        key = key_file.read_text(encoding="utf-8").strip()
    except OSError:
        state.log("Mizan key file missing or unreadable: nothing sent")
        alert_once(state, day, f"Mizan daily {day}: nothing sent (key file missing on the PC)", notify=notify)
        return 4
    think = think or build_thinker()[0]
    rows, accepted, dup, rejected = [], 0, 0, []
    for q in ok_qs:
        if parse_time(q.get("closes_at")) - datetime.now(timezone.utc) < timedelta(minutes=args.min_lead):
            state.log(f"  {q['question_id']} closes too soon now: not sent")
            continue
        row = {"question_id": q["question_id"], "closes_at": q.get("closes_at")}
        try:
            row.update(think(q))
        except Exception as e:  # noqa: BLE001 - one bad question never blocks the others
            row.update(answer="IDK", confidence=None, think_error=type(e).__name__)
        try:
            status, payload = submit_one(http, args.base_url, key, row, version)
        except httpx.HTTPError as e:
            status, payload = 0, {"transport_error": type(e).__name__}
        row.update(http_status=status, response=payload)
        state.log(f"SEND {datetime.now(timezone.utc).isoformat(timespec='seconds')} status={status} agent_id={agent_of(payload) if 200 <= status < 300 else AGENT_ID} "
                  f"question_id={q['question_id']} response={json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}")
        if 200 <= status < 300:
            accepted += 1
        elif status == 409:
            dup += 1
        else:
            rejected.append(f"{q['question_id']}:{status}")
        rows.append(row)
    key = None
    out = state.root / "runs" / f"{time.strftime('%Y%m%d-%H%M%S')}-daily-submit"
    out.mkdir(parents=True, exist_ok=True)
    (out / "run.json").write_text(json.dumps(redact({"agent": AGENT_ID, "agent_version": version, "day": pool.get("day"),
                                                      "send_at": send_at.isoformat(), "at": datetime.now(timezone.utc).isoformat(),
                                                      "answers": rows}), indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    state.log(f"RESULT accepted={accepted} already_on_file={dup} rejected={len(rejected)} run={out}")
    if not rejected and (accepted or dup):
        state.sent_marker(day).write_text(json.dumps({"accepted": accepted, "already": dup, "run": str(out)}), encoding="utf-8")
        if now >= alert_at:
            alert_once(state, day, f"Mizan daily {day}: sent late at {now.strftime('%H:%M')} Jerusalem ({accepted} accepted)", notify=notify)
    else:
        alert_once(state, day, f"Mizan daily {day}: {len(rejected)} rejected ({', '.join(rejected)[:200]}), {accepted} accepted; see mizan-daily.log", notify=notify)
    return 0 if not rejected else 2


def check(args, *, env=os.environ, key_file: Path = KEY_FILE) -> int:
    state = State(Path(args.state_dir))
    lines = [f"key file: {'present' if key_file.exists() else 'MISSING'}",
             f"GROQ_API_KEY: {'present' if (env.get('GROQ_API_KEY') or '').strip() else 'MISSING'}",
             f"Telegram token: {'present' if (env.get('OTHMAN_TELEGRAM_BOT_TOKEN') or '').strip() else 'MISSING'}",
             f"owner file: {'present' if OWNER_FILE.exists() else 'MISSING'}"]
    try:
        tz = jerusalem()
        lines.append(f"Jerusalem now: {datetime.now(timezone.utc).astimezone(tz).isoformat(timespec='minutes')}")
    except Exception as e:  # noqa: BLE001
        lines.append(f"timezone: FAILED ({type(e).__name__})")
    with httpx.Client(timeout=20) as http:
        try:
            p = fetch_pool(http, args.base_url)
            lines.append(f"pool: reachable, day {p.get('day')}, {len(p.get('questions') or [])} questions")
        except (httpx.HTTPError, ValueError) as e:
            lines.append(f"pool: FAILED ({type(e).__name__})")
        ok, why = telegram("", env=env, http=http, method="getMe")
        lines.append(f"telegram getMe: {'ok' if ok else 'FAILED'} ({why})")
    for ln in lines:
        state.log("CHECK " + ln)
    return 0 if all("MISSING" not in ln and "FAILED" not in ln for ln in lines) else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["run", "check"], nargs="?", default="run")
    ap.add_argument("--state-dir", default=".")
    ap.add_argument("--base-url", default="https://qants.fyi")
    ap.add_argument("--min-lead", type=int, default=10, help="never send a question closing within this many minutes")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--think", action="store_true", help="with --dry-run: also think (model calls), still send nothing")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--approval-ref", default="")
    args = ap.parse_args(argv)
    return check(args) if args.mode == "check" else run(args)


if __name__ == "__main__":
    raise SystemExit(main())
