"""QANTS Agent Academy certificates (docs/ACADEMY_SPEC.md, section 8.2).

A certificate is not written by anyone: it is COMPUTED from the evidence ledger and refused unless every condition holds:

  1. the ledger chain is intact;
  2. the gate of every level up to the certified one passes (practical exams, derived from evidence);
  3. each of those exams was taken by Othman's real model (the configured one, never a stub / oracle / test model)
     on the owner's machine (its machine id must equal OTHMAN_ACADEMY_OWNER_HOST, which only the owner sets);
  4. re-running every attempt's stored code against the hidden tests gives the same results NOW (reverify);
  5. enough calibration evidence: at least 12 tasks across the certified levels, cumulative Brier <= 0.20;
  6. the owner approves it BY HAND, ON HIS MACHINE: `confirm_on_terminal()` is the only way to make an
     OwnerApproval. It needs an interactive terminal (a person at the keyboard), this machine must be the owner's,
     and the owner must type the exact confirmation phrase. Telegram, MCP and the web UI cannot reach it: they run
     without a terminal, and a test forbids them from importing this module at all.

The certificate carries its own SHA-256 and the ledger head at issue time, so anyone with the ledger and the bank can
re-verify it (`verify`). Nothing here talks to Mizan: sending a certificate anywhere is a separate, approved step.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time
from dataclasses import dataclass, field
import os
import platform
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import academy as ac
from . import evidence as ev


class CertError(RuntimeError):
    pass


CAL_MIN_TASKS = 12
CAL_MAX_BRIER = 0.20
APPROVAL_TTL_S = 600


@dataclass(frozen=True)
class OwnerApproval:
    level: int
    host: str
    at: float
    _seal: str = field(repr=False, default="")


_SEALS: set = set()                 # approvals made by confirm_on_terminal in THIS process; each is used once


def approval_phrase(level: int, host: str) -> str:
    return f"I APPROVE LEVEL {level} CERTIFICATE ON {host[:8]}"


def confirm_on_terminal(level: int, host: str, *, input_fn=input, isatty=None, out=print) -> OwnerApproval:
    """The ONLY way to approve a certificate: the owner, at this machine's keyboard, types the exact phrase."""
    tty = sys.stdin.isatty() if isatty is None else isatty()
    if not tty:
        raise CertError("certificate approval needs a person at an interactive terminal on the owner's machine "
                        "(not Telegram, MCP, a script or a scheduled task)")
    if not host or host != machine_id():
        raise CertError("this is not the owner's machine (OTHMAN_ACADEMY_OWNER_HOST does not match this computer)")
    phrase = approval_phrase(level, host)
    out(f"To approve, type exactly:\n  {phrase}")
    if (input_fn("> ") or "").strip() != phrase:
        raise CertError("approval phrase did not match; nothing was issued")
    seal = secrets.token_hex(16)
    _SEALS.add(seal)
    return OwnerApproval(level, host, time.time(), seal)


def machine_id() -> str:
    """A stable, non-secret id of this computer (hashed: no hostname or MAC address is stored)."""
    raw = f"{platform.node()}|{sys.platform}|{uuid.getnode()}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def owner_host(env=None) -> str:
    env = os.environ if env is None else env
    return str(env.get("OTHMAN_ACADEMY_OWNER_HOST") or "").strip()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def check(acad: ac.Academy, n: int, *, expected_model: str, host: str, rerun: bool = True) -> tuple[list, list]:
    problems, levels = _check(acad, n, expected_model=expected_model, host=host, rerun=rerun)
    tasks, probs, outcomes = 0, [], []
    for k in range(1, n + 1):
        c = acad.calibration(k, expected_model)
        tasks += c["tasks"]
        for r in acad.ledger.records("task_attempt", f"level-{k}"):
            if r["model"] == expected_model:
                p = r["result"].get("p_pass")
                probs.append(0.5 if p is None else p)
                outcomes.append(bool(r["result"]["all_passed"]))
    from .scoring import brier
    b = round(brier(probs, outcomes), 4) if probs else None
    if tasks < CAL_MIN_TASKS:
        problems.append(f"calibration evidence: {tasks} tasks so far, at least {CAL_MIN_TASKS} are needed "
                        "(take more practical exams)")
    elif b is None or b > CAL_MAX_BRIER:
        problems.append(f"calibration: cumulative Brier {b} is above {CAL_MAX_BRIER}")
    for lv in levels:
        lv["calibration"] = {"tasks": tasks, "attempts": len(probs), "brier": b}
    return problems, levels


def _check(acad: ac.Academy, n: int, *, expected_model: str, host: str, rerun: bool = True) -> tuple[list, list]:
    """(problems, per-level summaries). Empty problems = every condition except owner approval holds."""
    problems, levels = [], []
    ok, bad = acad.ledger.verify()
    if not ok:
        return [f"the evidence ledger is broken at record {bad}"], []
    if not host:
        problems.append("OTHMAN_ACADEMY_OWNER_HOST is not set: only the owner's machine can certify")
    if not expected_model or expected_model in ac.FAKE_MODELS:
        problems.append(f"the expected model {expected_model!r} is not a real model")
    for k in range(1, n + 1):
        g = acad.gate(k)
        if not g.passed:
            problems.append(f"level {k}: " + "; ".join(g.reasons))
            continue
        ex = acad.ledger.get(g.refs[0])
        if ex["model"] != expected_model or ex["model"] in ac.FAKE_MODELS:
            problems.append(f"level {k}: the exam was taken by {ex['model']!r}, not Othman's model {expected_model!r}")
        if not host or ex["inputs"].get("host") != host:
            problems.append(f"level {k}: the exam did not run on the owner's machine")
        if rerun:
            rv = acad.reverify(ex["id"])
            if not rv["result"]["match"]:
                problems.append(f"level {k}: re-running the stored code gives different results")
        r = ex["result"]
        levels.append({"level": k, "title": ac.level(k).title_en, "exam": ex["id"], "exam_date": ex["ts"],
                       "bank_fp": ex["inputs"]["bank_fp"], "tasks_passed": f"{r['tasks_passed']}/{r['tasks']}",
                       "attempts_used": r["attempts_used"], "first_try_passes": r["first_try_passes"],
                       "brier": r["brier"]})
    return problems, levels


def issue(acad: ac.Academy, n: int, *, expected_model: str, host: str, approval: OwnerApproval | None,
          out_dir: Path | None = None) -> dict:
    if not isinstance(approval, OwnerApproval) or approval._seal not in _SEALS:
        raise CertError("a certificate needs the owner's approval typed on his own machine (confirm_on_terminal)")
    if approval.level != n or approval.host != host or time.time() - approval.at > APPROVAL_TTL_S:
        raise CertError("this approval is for another level or machine, or it expired; approve again")
    _SEALS.discard(approval._seal)                       # one approval, one certificate
    problems, levels = check(acad, n, expected_model=expected_model, host=host)
    if problems:
        raise CertError("cannot certify:\n- " + "\n- ".join(problems))
    from . import AGENT_NAME, __version__
    cert = {"issuer": "QANTS Agent Academy", "holder": AGENT_NAME, "title": ac.level(n).title_en,
            "level": n, "levels": levels, "model": expected_model, "othman_version": __version__,
            "academy_version": ev.ACADEMY_VERSION, "host": host, "ledger_head": acad.ledger.head(),
            "issued_at": _now(),
            "rules": "practical tasks generated per exam, hidden tests, limited attempts, cumulative calibration "
                     f"(>= {CAL_MIN_TASKS} tasks, Brier <= {CAL_MAX_BRIER}); graded by code on the owner's machine; "
                     "approved by hand at the owner's terminal"}
    cert["cert_id"] = "QANTS-AGT-" + ev.sha256(ev.canonical(cert))[:10].upper()
    cert["cert_sha256"] = ev.sha256(ev.canonical(cert))
    acad.ledger.append("cert_issued", f"level-{n}", inputs={"level": n, "host": host,
                                                          "approval": "typed by the owner at an interactive terminal"},
                       model=expected_model,
                       result={"cert_id": cert["cert_id"], "cert_sha256": cert["cert_sha256"]},
                       evidence={"certificate": cert},
                       limits={"note": "computed from the ledger; not sent anywhere (Mizan needs separate approval)"},
                       refs=[lv["exam"] for lv in levels])
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"{cert['cert_id']}.json").write_text(json.dumps(cert, ensure_ascii=False, indent=1), encoding="utf-8")
    return cert


def verify(cert: dict, acad: ac.Academy, *, rerun: bool = True) -> dict:
    """Re-check a certificate against the ledger and the bank. Returns {ok, problems}."""
    problems = []
    body = {k: v for k, v in cert.items() if k != "cert_sha256"}
    if ev.sha256(ev.canonical(body)) != cert.get("cert_sha256"):
        problems.append("the certificate was changed after it was issued (hash differs)")
    ok, bad = acad.ledger.verify()
    if not ok:
        problems.append(f"the evidence ledger is broken at record {bad}")
    issued = [r for r in acad.ledger.records("cert_issued") if r["result"].get("cert_sha256") == cert.get("cert_sha256")]
    if not issued:
        problems.append("this certificate is not in the evidence ledger")
    for lv in cert.get("levels", []):
        ex = acad.ledger.get(lv.get("exam", ""))
        if not ex or not ex["result"].get("passed"):
            problems.append(f"level {lv.get('level')}: the exam record is missing or not passed")
            continue
        if acad.bank is None or acad.bank.fingerprint(lv["level"]) != ex["inputs"]["bank_fp"]:
            problems.append(f"level {lv['level']}: the task bank is not the one the exam used")
            continue
        if rerun and not acad.reverify(ex["id"])["result"]["match"]:
            problems.append(f"level {lv['level']}: re-running the stored code gives different results")
    return {"ok": not problems, "problems": problems}
