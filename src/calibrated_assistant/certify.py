"""QANTS Agent Academy certificates (docs/ACADEMY_SPEC.md, section 8.2).

A certificate is not written by anyone: it is COMPUTED from the evidence ledger and refused unless every condition holds:

  1. the ledger chain is intact;
  2. the gate of every level up to the certified one passes (practical exams, derived from evidence);
  3. each of those exams was taken by Othman's real model (the configured one, never a stub / oracle / test model)
     on the owner's machine (its machine id must equal OTHMAN_ACADEMY_OWNER_HOST, which only the owner sets);
  4. re-running every attempt's stored code against the hidden tests gives the same results NOW (reverify);
  5. the owner approves the issue explicitly.

The certificate carries its own SHA-256 and the ledger head at issue time, so anyone with the ledger and the bank can
re-verify it (`verify`). Nothing here talks to Mizan: sending a certificate anywhere is a separate, approved step.
"""
from __future__ import annotations

import hashlib
import json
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


def issue(acad: ac.Academy, n: int, *, expected_model: str, host: str, owner_approval: bool,
          out_dir: Path | None = None) -> dict:
    if not owner_approval:
        raise CertError("a certificate needs the owner's explicit approval")
    problems, levels = check(acad, n, expected_model=expected_model, host=host)
    if problems:
        raise CertError("cannot certify:\n- " + "\n- ".join(problems))
    from . import AGENT_NAME, __version__
    cert = {"issuer": "QANTS Agent Academy", "holder": AGENT_NAME, "title": ac.level(n).title_en,
            "level": n, "levels": levels, "model": expected_model, "othman_version": __version__,
            "academy_version": ev.ACADEMY_VERSION, "host": host, "ledger_head": acad.ledger.head(),
            "issued_at": _now(),
            "rules": "practical tasks with hidden tests, limited attempts, calibration (Brier of p_pass); "
                     "graded by code on the owner's machine"}
    cert["cert_id"] = "QANTS-AGT-" + ev.sha256(ev.canonical(cert))[:10].upper()
    cert["cert_sha256"] = ev.sha256(ev.canonical(cert))
    acad.ledger.append("cert_issued", f"level-{n}", inputs={"level": n, "host": host}, model=expected_model,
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
