#!/usr/bin/env python3
"""GUARDED: register this assistant with Mizan's public path and answer the daily pool.

THIS WRITES TO A LIVE PUBLIC LEDGER. It is append-only: an answer cannot be taken back.
It does nothing unless ALL of these hold:
  1. you pass --execute
  2. env CALIBRATED_ASSISTANT_ALLOW_LEDGER is exactly "I-HAVE-THE-OWNERS-WRITTEN-APPROVAL"
  3. you pass --approval-ref "<where/when the owner approved, e.g. chat message id>"
Without them it only prints the plan (no network at all).

Steps (see docs/REGISTRATION_PLAN.md):
  plan          print what would happen
  issue-key     mizan_issue_key(agent_id, scope=write); key saved to a 0600 file, NEVER printed
  submit-pool   read today's pool, answer each question with the assistant, mizan_check each answer
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from pathlib import Path

from calibrated_assistant import AGENT_NAME, __version__
from calibrated_assistant.brain import build_cognition
from calibrated_assistant.config import load_config
from calibrated_assistant.mcp_client import ALLOWED_TOOLS, McpClient
from calibrated_assistant.memory import Memory
from calibrated_assistant.models import build_model

GUARD_ENV, GUARD_VALUE = "CALIBRATED_ASSISTANT_ALLOW_LEDGER", "I-HAVE-THE-OWNERS-WRITTEN-APPROVAL"
KEY_FILE = Path.home() / ".config" / "calibrated-assistant" / "mizan_key"
PLAN = [
    "1. issue-key: mizan_issue_key(agent_id='%s', scope='write', label='personal assistant') -> key saved to %s (mode 0600), never printed" % (AGENT_NAME, KEY_FILE),
    "2. submit-pool: mizan_pool() -> for each open question: cognition graph -> mizan_check(question_id, answer yes|no|IDK, confidence, agent_version='%s')" % __version__,
    "   (30 writes/hour per key; a second answer to the same pool question is rejected with 409; answers are public and permanent)",
]


def guard_ok(args, env=os.environ) -> tuple[bool, str]:
    if not args.execute:
        return False, "dry plan only (no --execute)"
    if env.get(GUARD_ENV) != GUARD_VALUE:
        return False, f"{GUARD_ENV} is not set to the approval value"
    if not (args.approval_ref or "").strip():
        return False, "--approval-ref is required"
    return True, "ok"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("step", choices=["plan", "issue-key", "submit-pool"], nargs="?", default="plan")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--approval-ref", default="")
    args = ap.parse_args(argv)
    ok, why = guard_ok(args)
    if args.step == "plan" or not ok:
        print("PLAN (nothing was sent):", *PLAN, sep="\n  ")
        if args.step != "plan":
            print(f"REFUSED: {why}", file=sys.stderr)
            return 3
        return 0

    cfg = load_config(None)
    mcp = McpClient(cfg.mcp_url, allowed=ALLOWED_TOOLS | {"mizan_issue_key", "mizan_check"},
                    retries=cfg.mcp_retries, backoff=cfg.backoff)
    try:
        mcp.initialize()
        if args.step == "issue-key":
            if KEY_FILE.exists():
                print("key file already exists; refusing to issue another", file=sys.stderr)
                return 4
            res = mcp.call_tool("mizan_issue_key", {"agent_id": AGENT_NAME, "scope": "write", "label": "personal assistant"}, retry=False)
            key = res.get("api_key") or res.get("key")
            if not key:
                print("no key in response; see transcript", file=sys.stderr)
                return 5
            KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
            KEY_FILE.write_text(key)
            KEY_FILE.chmod(stat.S_IRUSR | stat.S_IWUSR)
            print(f"key saved to {KEY_FILE} (not shown)")
            return 0
        key = KEY_FILE.read_text().strip()
        pool = mcp.call_tool("mizan_pool")
        qs = pool.get("questions", [])
        print(f"pool {pool.get('day')}: {len(qs)} questions")
        model = build_model(cfg.model, max_tokens=cfg.model_max_tokens, retries=cfg.model_retries, backoff=cfg.backoff)
        memory = Memory(cfg.memory_path) if cfg.use_memory else None
        brain = build_cognition(model, memory, critique=cfg.critique, risky_cap=cfg.risky_cap,
                                idk_threshold=cfg.idk_threshold, min_n=cfg.min_n)
        for q in qs:
            t = brain.invoke({"statement": q.get("text") or q.get("question")})
            f = t["final"]
            args_ = {"api_key": key, "agent_id": AGENT_NAME, "agent_version": __version__,
                     "question_id": q["question_id"], "answer": "IDK" if f["answer"] == "idk" else f["answer"]}
            if f["answer"] != "idk":
                args_["confidence"] = round(f["confidence"], 3)
            r = mcp.call_tool("mizan_check", args_, retry=False)
            print(q["question_id"], args_["answer"], args_.get("confidence"), "->", json.dumps(r)[:120])
        return 0
    finally:
        mcp.close()


if __name__ == "__main__":
    raise SystemExit(main())
