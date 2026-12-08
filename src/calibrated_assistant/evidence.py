"""Evidence ledger for the QANTS Agent Academy (docs/ACADEMY_SPEC.md, section 4.2).

One append-only JSONL file. Every record MUST carry the six fields the owner's rules require:
inputs, model, code_version, result, evidence, limits. A record missing any of them is refused.

Records are hash-chained: `hash` = SHA-256 of the canonical record without `hash`, and `prev` = the previous hash.
`verify()` recomputes the whole chain; one hand-edited line breaks it, and the academy refuses to work on a broken
ledger. Honest limit: the chain detects edits, it cannot stop someone who owns the disk from rewriting the whole file;
phase 3 pins `head()` outside this machine when a certificate is issued.

This module never talks to Mizan or to any network.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import subprocess
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path

REQUIRED_FIELDS = ("inputs", "model", "code_version", "result", "evidence", "limits")
GENESIS = "0" * 64
KINDS = {"study", "skill_test", "task_attempt", "exam_attempt", "error_analysis", "reverify", "level_passed",
         "cert_issued",
         # reserved for later phases (ACADEMY_SPEC 4.2)
         "build_run", "build_report", "mizan_submission"}
# The academy's own version. NOT the package __version__: that one is sent to Mizan with every pool answer
# (pool.py), so changing it would change Mizan's records. It changes only with the owner's approval.
ACADEMY_VERSION = "academy-1.0"
FINGERPRINT_MODULES = ("academy.py", "certify.py", "evidence.py", "skills.py", "sandbox.py", "scoring.py")


class LedgerError(RuntimeError):
    pass


def canonical(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def sha256(text: str | bytes) -> str:
    return hashlib.sha256(text if isinstance(text, bytes) else text.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


_CODE_VERSION: dict | None = None


def code_version() -> dict:
    """Othman's version + one SHA-256 over the academy-relevant modules (works without git) + git commit if known."""
    global _CODE_VERSION
    if _CODE_VERSION is None:
        from . import __version__
        h = hashlib.sha256()
        pkg = resources.files(__package__)
        for name in FINGERPRINT_MODULES:
            try:
                h.update(name.encode() + b"\0" + pkg.joinpath(name).read_bytes() + b"\0")
            except OSError:
                h.update(name.encode() + b"\0missing\0")
        git = None
        try:
            root = Path(__file__).resolve().parents[2]
            if (root / ".git").exists():
                git = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True,
                                     timeout=5).stdout.strip() or None
        except Exception:
            git = None
        _CODE_VERSION = {"othman": __version__, "academy": ACADEMY_VERSION, "modules_sha": h.hexdigest(), "git": git}
    return dict(_CODE_VERSION)


class Ledger:
    def __init__(self, path: Path | str):
        self.path = Path(path)

    # ------------------------------------------------------------------ read
    def records(self, kind: str | None = None, subject: str | None = None) -> list[dict]:
        if not self.path.is_file():
            return []
        out = []
        with self.path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    r = {"kind": "__corrupt__", "raw": line}
                if (kind is None or r.get("kind") == kind) and (subject is None or r.get("subject") == subject):
                    out.append(r)
        return out

    def get(self, rid: str) -> dict | None:
        return next((r for r in self.records() if r.get("id") == rid), None)

    def head(self) -> str:
        recs = self.records()
        return recs[-1].get("hash", "") if recs else GENESIS

    def verify(self) -> tuple[bool, int | None]:
        """(True, None) when every hash and link is intact, else (False, index of the first bad record)."""
        prev = GENESIS
        for i, r in enumerate(self.records()):
            if r.get("kind") == "__corrupt__" or r.get("prev") != prev:
                return False, i
            body = {k: v for k, v in r.items() if k != "hash"}
            if sha256(canonical(body)) != r.get("hash"):
                return False, i
            prev = r["hash"]
        return True, None

    # ------------------------------------------------------------------ write
    def append(self, kind: str, subject: str, *, inputs, model, result, evidence, limits, refs=(),
               code_version_override: dict | None = None) -> dict:
        if kind not in KINDS:
            raise LedgerError(f"unknown record kind {kind!r}")
        given = {"inputs": inputs, "model": model, "result": result, "evidence": evidence, "limits": limits,
                 "code_version": code_version_override or code_version()}
        missing = [k for k in REQUIRED_FIELDS if given.get(k) is None or given.get(k) == ""]
        if missing:
            raise LedgerError("a test record must carry " + ", ".join(REQUIRED_FIELDS) + f"; missing: {missing}")
        ok, bad = self.verify()
        if not ok:
            raise LedgerError(f"the ledger is broken at record {bad}; refusing to append")
        ts = _now()
        rec = {"id": f"ev-{ts.replace('-', '').replace(':', '')}-{secrets.token_hex(3)}", "ts": ts, "kind": kind,
               "subject": subject, **{k: given[k] for k in REQUIRED_FIELDS}, "refs": list(refs), "prev": self.head()}
        rec["hash"] = sha256(canonical(rec))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(canonical(rec) + "\n")
            f.flush()
            os.fsync(f.fileno())
        return rec


def default_ledger(env=None) -> Ledger:
    from .paths import app_data_dir
    return Ledger(app_data_dir(env) / "academy" / "ledger.jsonl")
