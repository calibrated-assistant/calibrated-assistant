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
  dry-run-pool  the same thinking, but NOTHING is sent: no key, no guard, no mizan_check (it is not even allowed)

For each pool question the assistant reads the public source the question names (GET only, allowlisted hosts, no keys;
see src/calibrated_assistant/webtool.py) and every fetch is saved under runs/<time>-pool-*/ with the answer.
If a source cannot be read, the answer is IDK. A second answer to a question already on file is rejected by the
server (409); that is recorded and never retried.
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import time
from pathlib import Path

from calibrated_assistant import AGENT_NAME, __version__
from calibrated_assistant.brain import build_cognition
from calibrated_assistant.config import load_config
from calibrated_assistant.mcp_client import ALLOWED_TOOLS, McpClient
from calibrated_assistant.memory import Memory
from calibrated_assistant.models import build_model
from calibrated_assistant.pool import answer_pool, redact
from calibrated_assistant.report import pool_report

GUARD_ENV, GUARD_VALUE = "CALIBRATED_ASSISTANT_ALLOW_LEDGER", "I-HAVE-THE-OWNERS-WRITTEN-APPROVAL"
KEY_FILE = Path.home() / ".config" / "calibrated-assistant" / "mizan_key"
PLAN = [
    "1. issue-key: mizan_issue_key(agent_id='%s', scope='write', label='personal assistant') -> key saved to %s (mode 0600), never printed" % (AGENT_NAME, KEY_FILE),
    "2. submit-pool: mizan_pool() -> for each open question: cognition graph -> mizan_check(question_id, answer yes|no|IDK, confidence, agent_version='%s')" % __version__,
    "   (each question's named public source is read first: GET only, allowlisted hosts; unreadable -> IDK)",
    "   (30 writes/hour per key; a second answer to the same pool question is rejected with 409; answers are public and permanent)",
    "3. dry-run-pool: the same thinking with nothing sent (no key, no guard); artifacts saved under runs/",
]


def guard_ok(args, env=os.environ) -> tuple[bool, str]:
    if not args.execute:
        return False, "dry plan only (no --execute)"
    if env.get(GUARD_ENV) != GUARD_VALUE:
        return False, f"{GUARD_ENV} is not set to the approval value"
    if not (args.approval_ref or "").strip():
        return False, "--approval-ref is required"
    return True, "ok"


def run_pool_with(mcp, cfg, *, submit: bool, key: str | None = None) -> list[str]:
    """Think about (and optionally submit) today's pool; save artifacts; return the lines to print."""
    model = build_model(cfg.model, max_tokens=cfg.model_max_tokens, retries=cfg.model_retries, backoff=cfg.backoff)
    memory = Memory(cfg.memory_path) if cfg.use_memory else None
    brain = build_cognition(model, memory, critique=cfg.critique, risky_cap=cfg.risky_cap,
                            idk_threshold=cfg.idk_threshold, min_n=cfg.min_n,
                            cited_cap=cfg.cited_cap, memory_cap=cfg.memory_cap,
                            tool_verified_cap=cfg.tool_verified_cap)
    try:
        rec = answer_pool(mcp, brain, submit=submit, key=key)
    finally:
        if memory:
            memory.close()
    out = Path(cfg.out_dir) / f"{time.strftime('%Y%m%d-%H%M%S')}-pool-{'submit' if submit else 'dryrun'}-{'stub' if model.is_stub else 'llm'}"
    out.mkdir(parents=True, exist_ok=True)
    rec = redact(rec)
    (out / "run.json").write_text(json.dumps(rec, indent=2, ensure_ascii=False, default=str))
    (out / "fetch_log.json").write_text(json.dumps({r["question_id"]: r.get("fetch_log", []) for r in rec["answers"]}, indent=2))
    (out / "REPORT.md").write_text(pool_report(rec))
    lines = [f"pool {rec['day']}: {len(rec['answers'])} questions ({'SUBMITTED' if submit else 'DRY RUN, nothing sent'}); artifacts: {out}"]
    for r in rec["answers"]:
        if r.get("skipped"):
            lines.append(f"{r['question_id']} skipped: {r['skipped']}")
            continue
        p = r.get("p_yes")
        tail = f" error={r['error'][:100]}" if r.get("error") else (f" -> {json.dumps(r.get('receipt'))[:100]}" if submit else "")
        lines.append(f"{r['question_id']} {r['answer']} conf={r['confidence']} p(yes)={'-' if p is None else format(p, '.3f')} [{r.get('first_source')}]{tail}")
    return lines


def run_pool(*, submit: bool) -> int:
    """Dry run: read-only tools only (mizan_check is not even allowed); no key is read."""
    assert not submit
    cfg = load_config(None)
    mcp = McpClient(cfg.mcp_url, allowed=ALLOWED_TOOLS, retries=cfg.mcp_retries, backoff=cfg.backoff)
    try:
        mcp.initialize()
        print(*run_pool_with(mcp, cfg, submit=False), sep="\n")
        return 0
    finally:
        mcp.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("step", choices=["plan", "issue-key", "submit-pool", "dry-run-pool"], nargs="?", default="plan")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--approval-ref", default="")
    args = ap.parse_args(argv)
    if args.step == "dry-run-pool":
        return run_pool(submit=False)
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
        print(*run_pool_with(mcp, cfg, submit=True, key=key), sep="\n")
        return 0
    finally:
        mcp.close()


if __name__ == "__main__":
    raise SystemExit(main())
