"""Answer the Mizan daily pool: read it, think about each question, and (only when told to) submit.

`answer_pool(..., submit=False)` is a DRY RUN: it reads the public pool and thinks, and sends nothing.
`submit=True` is only ever used by the guarded script `scripts/register_and_check.py`.

Each question carries the public source that will decide it; the cognition graph's "forecast" branch reads
that source's current public data (see webtool.py / forecast.py) and the full list of fetches is stored with
the answer, so a human can audit what was looked at.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from . import AGENT_NAME, __version__
from .mcp_client import McpError

_SECRET_VALUE = re.compile(r"mzk_[A-Za-z0-9._~+/-]+=*")


def redact(obj):
    """Remove anything that looks like a Mizan key from any nested value."""
    if isinstance(obj, str):
        return _SECRET_VALUE.sub("[redacted-key]", obj)
    if isinstance(obj, dict):
        return {k: ("[redacted]" if str(k).lower() in {"api_key", "key", "authorization"} else redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(x) for x in obj]
    return obj


def question_state(q: dict) -> dict:
    """The cognition-graph input for one pool question."""
    return {"statement": q.get("text") or q.get("question") or "",
            "source": {"resolution_url": q.get("resolution_url") or "", "resolution_rule": q.get("resolution_rule") or ""}}


def answer_pool(mcp, brain, *, submit: bool, key: str | None = None, order_first: str | None = None) -> dict:
    """Return a record of what was thought (and, if submit=True, what the server said)."""
    if submit and not key:
        raise ValueError("submit=True needs the key")
    pool = mcp.call_tool("mizan_pool")
    qs = list(pool.get("questions") or [])
    if order_first:  # e.g. answer the question that closes soonest first
        qs.sort(key=lambda q: q.get("question_id") != order_first)
    rows = []
    for q in qs:
        qid = q["question_id"]
        row: dict = {"question_id": qid, "question": q.get("question"), "closes_at": q.get("closes_at"),
                     "status": q.get("status"), "resolution_source": q.get("resolution_source")}
        if q.get("status") not in (None, "open"):
            row.update(skipped=f"question is {q.get('status')}")
            rows.append(row)
            continue
        t = brain.invoke(question_state(q))
        f = t["final"]
        answer = "IDK" if f["answer"] == "idk" else f["answer"]
        confidence = None if answer == "IDK" else round(float(f["confidence"]), 3)
        row.update(answer=answer, confidence=confidence, plan=t.get("plan"), first_source=t.get("first_source"),
                   p_yes=(t.get("forecast") or {}).get("p_yes"), evidence=(t.get("first") or {}).get("rationale"),
                   forecast=t.get("forecast"), trace=f.get("trace"), failures=t.get("failures"),
                   fetch_log=t.get("fetch_log") or [])
        if submit:
            args = {"api_key": key, "agent_id": AGENT_NAME, "agent_version": __version__, "question_id": qid, "answer": answer}
            if confidence is not None:
                args["confidence"] = confidence
            try:
                row["receipt"] = redact(mcp.call_tool("mizan_check", args, retry=False))
            except McpError as e:  # e.g. 409: already answered. Record it; never retry a write.
                row["error"] = redact(str(e))
        rows.append(row)
    return {"agent": AGENT_NAME, "agent_version": __version__, "submitted": submit, "day": pool.get("day"),
            "day_sha256": pool.get("day_sha256"), "at": datetime.now(timezone.utc).isoformat(), "answers": rows}
