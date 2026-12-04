"""Pool answering: dry run sends nothing, submit sends one answer per question, IDK carries no confidence."""
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from calibrated_assistant import AGENT_NAME, __version__
from calibrated_assistant.brain import build_cognition
from calibrated_assistant.mcp_client import ALLOWED_TOOLS, McpClient, McpError, ToolNotAllowed
from calibrated_assistant.pool import answer_pool, question_state, redact
from calibrated_assistant.report import pool_report
from calibrated_assistant.webtool import PublicFetcher

NOW = datetime(2026, 12, 4, 15, 10, tzinfo=timezone.utc)
OM_URL = ("https://archive-api.open-meteo.com/v1/archive?latitude=-23.5505&longitude=-46.6333&start_date=2026-12-05"
          "&end_date=2026-12-05&daily=temperature_2m_max&timezone=America/Sao_Paulo")
FAKE_ECHO = "mzk_" + "fake-echo-in-a-test"   # built in pieces: this is a dummy, not a credential
POOL = {"day": "2026-12-04", "day_sha256": "ab" * 32, "questions": [
    {"question_id": "mzpool-2026-12-04-02", "status": "open", "closes_at": "2026-12-04T18:00:00+02:00",
     "question": "Will the Open-Meteo archive daily maximum 2-metre temperature at 23.5505S, 46.6333W (Sao Paulo, America/Sao_Paulo date 2026-12-05) be at least 27.0 degrees Celsius?",
     "resolution_url": OM_URL, "resolution_rule": "GET ...", "resolution_source": "Open-Meteo"},
    {"question_id": "mzpool-2026-12-04-09", "status": "open", "closes_at": "2026-12-04T21:00:00+02:00",
     "question": "Will something be at least 5?", "resolution_url": "https://example.org/unknown", "resolution_rule": ""},
    {"question_id": "mzpool-2026-12-03-01", "status": "closed", "question": "old", "resolution_url": OM_URL},
]}


class FakeMcp:
    def __init__(self, fail_on=None):
        self.calls, self.fail_on = [], fail_on

    def call_tool(self, name, arguments=None, *, retry=True):
        self.calls.append((name, arguments, retry))
        if name == "mizan_pool":
            return POOL
        if name == "mizan_check":
            if arguments["question_id"] == self.fail_on:
                raise McpError("tool mizan_check returned isError: 409 already answered")
            return {"prediction_id": "mzp_x", "sha256": "00", "api_key_echo": FAKE_ECHO}
        raise AssertionError(name)


def brain(scripted, value=30.1):
    def make():
        def h(req):
            return httpx.Response(200, json={"daily": {"time": ["2026-12-05"], "temperature_2m_max": [value]}})
        return PublicFetcher(transport=httpx.MockTransport(h), sleep=lambda s: None)
    return build_cognition(scripted(), None, fetcher_factory=make, now=NOW)


def test_question_state_carries_the_named_source():
    s = question_state(POOL["questions"][0])
    assert s["source"]["resolution_url"] == OM_URL and s["statement"].startswith("Will the Open-Meteo")


def test_dry_run_sends_nothing_and_records_the_thinking(scripted):
    mcp = FakeMcp()
    rec = answer_pool(mcp, brain(scripted), submit=False)
    assert [c[0] for c in mcp.calls] == ["mizan_pool"]                     # no mizan_check at all
    assert rec["submitted"] is False and rec["day"] == "2026-12-04"
    a = {r["question_id"]: r for r in rec["answers"]}
    assert a["mzpool-2026-12-04-02"]["answer"] == "yes" and 0.85 < a["mzpool-2026-12-04-02"]["confidence"] <= 0.95
    assert a["mzpool-2026-12-04-02"]["fetch_log"][0]["url"].startswith("https://api.open-meteo.com/")
    assert a["mzpool-2026-12-04-09"]["answer"] == "IDK" and a["mzpool-2026-12-04-09"]["confidence"] is None   # unreadable source -> IDK
    assert a["mzpool-2026-12-03-01"]["skipped"].startswith("question is closed")


def test_submit_sends_one_answer_per_open_question_with_idk_unconfidenced(scripted):
    mcp = FakeMcp()
    rec = answer_pool(mcp, brain(scripted), submit=True, key="mzk_SECRET", order_first="mzpool-2026-12-04-02")
    checks = [c for c in mcp.calls if c[0] == "mizan_check"]
    assert len(checks) == 2 and all(c[2] is False for c in checks)          # never retried
    first, second = checks[0][1], checks[1][1]
    assert first["question_id"] == "mzpool-2026-12-04-02" and first["answer"] == "yes" and 0.85 < first["confidence"] <= 0.95
    assert first["agent_id"] == AGENT_NAME and first["agent_version"] == __version__
    assert second["answer"] == "IDK" and "confidence" not in second
    blob = json.dumps(rec)
    assert "mzk_SECRET" not in blob and FAKE_ECHO not in blob and "fake-echo" not in blob          # keys never reach the artifacts


def test_a_409_is_recorded_not_retried_and_does_not_stop_the_rest(scripted):
    mcp = FakeMcp(fail_on="mzpool-2026-12-04-02")
    rec = answer_pool(mcp, brain(scripted), submit=True, key="k")
    a = {r["question_id"]: r for r in rec["answers"]}
    assert "409" in a["mzpool-2026-12-04-02"]["error"] and "receipt" in a["mzpool-2026-12-04-09"]
    assert sum(1 for c in mcp.calls if c[0] == "mizan_check") == 2


def test_submit_requires_a_key(scripted):
    with pytest.raises(ValueError):
        answer_pool(FakeMcp(), brain(scripted), submit=True)


def test_redact():
    assert "mzk_" not in json.dumps(redact({"a": "x mzk_AbC-1.2 y", "api_key": "mzk_zzz", "n": [{"key": "v"}]}))


def test_report_lists_every_fetch_and_the_mode(scripted):
    rec = answer_pool(FakeMcp(), brain(scripted), submit=False)
    md = pool_report(rec)
    assert "DRY RUN - nothing was sent" in md and "Public fetches (GET only)" in md
    assert "https://api.open-meteo.com/v1/forecast" in md and "mzpool-2026-12-04-02" in md


def test_dry_run_client_cannot_even_call_mizan_check():
    assert "mizan_check" not in ALLOWED_TOOLS and "mizan_issue_key" not in ALLOWED_TOOLS
    with pytest.raises(ToolNotAllowed):
        McpClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))).call_tool("mizan_check")


def _script():
    spec = importlib.util.spec_from_file_location("register_and_check", Path(__file__).parent.parent / "scripts" / "register_and_check.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_ledger_script_guard_unchanged_and_dry_run_step_exists(capsys):
    m = _script()
    assert "dry-run-pool" in m.__doc__ and m.main(["submit-pool"]) == 3              # no --execute: refused
    assert m.main(["submit-pool", "--execute"]) == 3                                 # no env guard / approval: refused
    ok, why = m.guard_ok(type("A", (), {"execute": True, "approval_ref": "ref"})(), env={m.GUARD_ENV: m.GUARD_VALUE})
    assert ok and why == "ok"
    assert not m.guard_ok(type("A", (), {"execute": True, "approval_ref": ""})(), env={m.GUARD_ENV: m.GUARD_VALUE})[0]
    assert m.main(["plan"]) == 0 and "dry-run-pool" in capsys.readouterr().out
