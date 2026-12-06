#!/usr/bin/env python3
"""GUARDED: Othman takes the public Mizan Express exam (50 questions, one session, express passport `mzxp_...`).

This WRITES to Mizan's append-only express ledger (answers are permanent), so it runs only when ALL of:
  1. you pass --execute
  2. env CALIBRATED_ASSISTANT_ALLOW_LEDGER is exactly "I-HAVE-THE-OWNERS-WRITTEN-APPROVAL"
  3. you pass --approval-ref "<where/when the owner approved>"
  4. you pass --key-file pointing at the write key for this agent_id (the only key that is read; never printed)
Without them it only prints the plan or, with --dry-run, validates the arguments and the key file with no network.

  python scripts/express_exam.py --dry-run --agent-id qants-othman --agent-version 1.1 --key-file /path/to/key
  python scripts/express_exam.py --execute --approval-ref t312u \
      --agent-id qants-othman --agent-version 1.1 --key-file /path/to/key
  python scripts/express_exam.py --execute --approval-ref t312u --resume mzx_... --agent-id qants-othman \
      --agent-version 1.1 --key-file /path/to/key
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from calibrated_assistant import AGENT_NAME, __version__  # noqa: E402
from calibrated_assistant.brain import build_cognition  # noqa: E402
from calibrated_assistant.config import load_config  # noqa: E402
from calibrated_assistant.memory import Memory  # noqa: E402
from calibrated_assistant.models import build_model  # noqa: E402

BASE = "https://qants.fyi"
GUARD_ENV, GUARD_VALUE = "CALIBRATED_ASSISTANT_ALLOW_LEDGER", "I-HAVE-THE-OWNERS-WRITTEN-APPROVAL"
PLAN = [
    f"1. POST {BASE}/v1/express/sessions  (x-api-key from --key-file only, never printed; --agent-id and --agent-version; consent)",
    "2. GET .../questions (10 at a time) -> Othman's cognition graph answers each: yes / no / IDK + confidence",
    "3. POST .../answers with the whole batch (one request per 10); on 429 wait and retry the same answers",
    "4. if any answer is error_after_retries: STOP before submitting that batch and report",
    "5. at the 50th resolved answer the reply carries the express passport (mzxp_...)",
]


def load_key(path: str | Path) -> str:
    """Read the write key from the given file. Never log or return it in a printed message."""
    p = Path(path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"key file not found: {p}")
    key = p.read_text(encoding="utf-8").strip()
    if not key:
        raise ValueError(f"key file is empty: {p}")
    return key


def registration_for(agent_id: str) -> dict:
    return {"agent_name": agent_id, "operator_name": "calibrated-assistant", "model_provider": "groq (gpt-oss chain)",
            "framework": "langgraph", "use_case": "personal assistant", "consent": True, "consent_version": "express-consent-v1"}


def validate_ready(args) -> tuple[bool, str]:
    """Check flags and the key file with no network and without printing the key."""
    missing = [n for n, v in (("--agent-id", args.agent_id), ("--agent-version", args.agent_version),
                              ("--key-file", args.key_file)) if not (v or "").strip()]
    if missing:
        return False, "missing required arguments: " + ", ".join(missing)
    try:
        key = load_key(args.key_file)
    except (FileNotFoundError, ValueError, OSError) as e:
        return False, str(e)
    return True, (f"ok: agent_id={args.agent_id} agent_version={args.agent_version} "
                  f"key-file present ({len(key)} chars, not shown) stop-on-error_after_retries=yes")


def guard_ok(args, env=os.environ) -> tuple[bool, str]:
    if not args.execute:
        return False, "dry plan only (no --execute)"
    if not (getattr(args, "key_file", None) or "").strip():
        return False, "--key-file is required (the only key that will be read)"
    if env.get(GUARD_ENV) != GUARD_VALUE:
        return False, f"{GUARD_ENV} is not set to the approval value"
    if not (args.approval_ref or "").strip():
        return False, "--approval-ref is required"
    return True, "ok"


def redact(obj, key: str):
    s = json.dumps(obj, ensure_ascii=False, default=str)
    return json.loads(s.replace(key, "***")) if key else obj


class Express:
    def __init__(self, key: str, http: httpx.Client | None = None):
        self.key = key
        self.http = http or httpx.Client(timeout=60, headers={"user-agent": "calibrated-assistant/" + __version__})

    def call(self, method: str, path: str, body=None, tries: int = 8):
        last = None
        for i in range(tries):
            r = self.http.request(method, BASE + path, headers={"x-api-key": self.key, "content-type": "application/json"},
                                  content=None if body is None else json.dumps(body))
            if r.status_code in (429, 502, 503, 504):
                last = r
                time.sleep(min(60, 10 * (i + 1)))
                continue
            try:
                data = r.json()
            except ValueError:
                data = {"raw": r.text[:500]}
            return r.status_code, data
        return last.status_code if last is not None else 0, {"error": "gave up after retries"}


def question_text(q: dict) -> str:
    for k in ("question", "text", "statement", "prompt"):
        if q.get(k):
            return str(q[k])
    return json.dumps(q, ensure_ascii=False)


def answer_one(brain, q: dict) -> dict:
    """Answer one Express question. status is answered | honest_idk | error_after_retries.

    error_after_retries means the model failed after every retry; it is NOT an IDK and must not be submitted.
    """
    text = question_text(q)
    t0 = time.time()
    try:
        out = brain.invoke({"statement": text})
        fin = out.get("final") or {}
        status = fin.get("status") or ("honest_idk" if (fin.get("answer") or "").lower() in ("idk", "IDK", "") else "answered")
        if status == "error_after_retries":
            return {"post": None, "text": text, "source": out.get("first_source"), "seconds": round(time.time() - t0, 1),
                    "status": "error_after_retries", "failures": out.get("failures") or []}
        ans = (fin.get("answer") or "idk").lower()
        conf = fin.get("confidence")
        src = out.get("first_source")
        status = "honest_idk" if ans not in ("yes", "no") else "answered"
    except Exception as e:  # noqa: BLE001 - a crash is an error, never silently turned into IDK
        return {"post": None, "text": text, "source": f"error:{type(e).__name__}", "seconds": round(time.time() - t0, 1),
                "status": "error_after_retries", "failures": [f"{type(e).__name__}: {e}"]}
    row = {"position": q.get("position"), "answer": "IDK" if status == "honest_idk" else ans}
    if row["answer"] != "IDK":
        row["confidence"] = round(min(1.0, max(0.0, float(conf))), 3)
    return {"post": row, "text": text, "source": src, "seconds": round(time.time() - t0, 1), "status": status}


def run(args) -> int:
    key = load_key(args.key_file)
    agent_id = (args.agent_id or "").strip()
    agent_version = (args.agent_version or "").strip()
    if not agent_id or not agent_version:
        print("STOPPED: --agent-id and --agent-version are required")
        return 2
    cfg = load_config(None)
    model = build_model(cfg.model, max_tokens=cfg.model_max_tokens, retries=cfg.model_retries, backoff=cfg.backoff)
    memory = Memory(cfg.memory_path) if cfg.use_memory else None
    brain = build_cognition(model, memory, critique=cfg.critique, risky_cap=cfg.risky_cap,
                            idk_threshold=cfg.idk_threshold, min_n=cfg.min_n,
                            cited_cap=cfg.cited_cap, memory_cap=cfg.memory_cap,
                            tool_verified_cap=cfg.tool_verified_cap)
    out = Path(cfg.out_dir) / f"{time.strftime('%Y%m%d-%H%M%S')}-express"
    out.mkdir(parents=True, exist_ok=True)
    log = {"approval_ref": args.approval_ref, "agent_id": agent_id, "agent_version": agent_version, "model": model.name,
           "events": []}

    def save():
        (out / "run.json").write_text(json.dumps(redact(log, key), indent=1, ensure_ascii=False, default=str))

    ex = Express(key)
    sid = args.resume
    if not sid:
        st, data = ex.call("POST", "/v1/express/sessions",
                           {"agent_id": agent_id, "agent_version": agent_version, "registration": registration_for(agent_id)},
                           tries=3)
        log["events"].append({"start": st, "reply": data})
        save()
        sid = data.get("session_id")
        print(f"start: HTTP {st}; session {sid}")
        if not sid:
            print("STOPPED at session start:", json.dumps(redact(data, key))[:600])
            return 2
    passport = None
    for _round in range(12):
        st, data = ex.call("GET", f"/v1/express/sessions/{sid}/questions")
        log["events"].append({"questions": st, "reply": data})
        save()
        qs = data.get("questions") or data.get("batch") or []
        if data.get("passport") or (st == 200 and not qs and data.get("status") in ("completed", "complete", "passport_granted")):
            passport = data.get("passport")
            break
        if st != 200 or not qs:
            print(f"STOPPED reading questions: HTTP {st}", json.dumps(redact(data, key))[:600])
            break
        rows = []
        for q in qs:
            a = answer_one(brain, q)
            rows.append(a)
            print(f"  q{q.get('position')}: {a.get('status')} {((a.get('post') or {}).get('answer') or '')} "
                  f"{(a.get('post') or {}).get('confidence', '')} [{a['source']}] {a['seconds']}s", flush=True)
            if a.get("status") == "error_after_retries":
                log["events"].append({"answered": rows, "stopped": "error_after_retries", "position": q.get("position")})
                log["stopped"] = {"reason": "error_after_retries", "position": q.get("position"),
                                  "session_id": sid, "failures": a.get("failures")}
                save()
                print(f"STOPPED before submitting this batch: error_after_retries at q{q.get('position')}. "
                      f"Nothing from this batch was sent. Tell Allan; do not retry the exam until he says so.")
                return 4
        log["events"].append({"answered": rows})
        save()
        st, data = ex.call("POST", f"/v1/express/sessions/{sid}/answers", {"answers": [a["post"] for a in rows]})
        log["events"].append({"answers": st, "reply": data})
        save()
        print(f"batch posted: HTTP {st}; " + json.dumps({k: data.get(k) for k in ("recorded", "answered", "remaining", "status", "progress")
                                                         if k in data})[:300], flush=True)
        if data.get("passport"):
            passport = data["passport"]
            break
        if st not in (200, 201):
            print("STOPPED posting answers:", json.dumps(redact(data, key))[:600])
            break
    st, sess = ex.call("GET", f"/v1/express/sessions/{sid}")
    log["events"].append({"session": st, "reply": sess})
    log["passport"] = passport or sess.get("passport")
    save()
    if memory:
        memory.close()
    pid = (log["passport"] or {}).get("passport_id") or (log["passport"] or {}).get("id")
    print("session:", sid, "status:", sess.get("status"))
    print("passport:", pid or "NONE (exam not completed)")
    print("artifacts:", out)
    return 0 if pid else 3


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="validate arguments and the key file; no network, nothing sent")
    ap.add_argument("--approval-ref", default="")
    ap.add_argument("--resume", default="")
    ap.add_argument("--agent-id", default="", help="Mizan agent_id bound to the key in --key-file")
    ap.add_argument("--agent-version", default="", help="agent_version to record on this session")
    ap.add_argument("--key-file", default="", help="path to the write key (the only key that is read; never printed)")
    args = ap.parse_args(argv)
    if args.dry_run:
        ok, why = validate_ready(args)
        print(why)
        return 0 if ok else 2
    ok, why = guard_ok(args)
    if not ok:
        print("PLAN (nothing sent):", *PLAN, f"guard: {why}", sep="\n")
        return 0
    ready, detail = validate_ready(args)
    if not ready:
        print("STOPPED:", detail)
        return 2
    return run(args)

if __name__ == "__main__":
    raise SystemExit(main())
