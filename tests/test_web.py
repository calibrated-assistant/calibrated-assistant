import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from calibrated_assistant.memory import Memory
from calibrated_assistant.web import create_app, sanitize, thought_to_steps
from calibrated_assistant.mcp_client import McpClient
import httpx


class _Scripted:
    is_stub = False
    name = "scripted"

    def answer(self, statement, context=""):
        from calibrated_assistant.models import Answer
        return Answer("no", 0.9, rationale="r", raw={"api_key": "mzk_SHOULDBEGONE", "body": "x"})

    def critique(self, statement, first, flags):
        return first


def _app(tmp_path, mcp_handler=None):
    mem = Memory(tmp_path / "m.sqlite3")
    mem.record(source="t", statement="The capital of Australia is Sydney.", category="geography",
               answer="no", confidence=0.99, p_true=0.02, truth=False, method="model", qid="q06")
    runs = tmp_path / "runs" / "demo-practice"
    runs.mkdir(parents=True)
    (runs / "run.json").write_text(json.dumps({
        "model": "scripted", "dry_run": False, "result": {
            "score": {"brier": 0.0007, "accuracy": 1, "mean_confidence": 0.97},
            "calibration": {"label": "well-calibrated"},
            "result_url": "https://qants.fyi/try/r/demo",
            "review": [{"id": "q01", "truth": True, "squared_error": 0.0004}],
        },
        "thoughts": {"q01": {"statement": "s", "first_source": "tool",
                             "percept": {"category": "math_crypto", "risk_flags": []},
                             "plan": {"action": "lookup", "why": "tool"},
                             "final": {"answer": "yes", "confidence": 1, "trace": ["tool-verified"]}}},
        "probs": {"q01": 0.98},
    }))
    def factory():
        if mcp_handler is None:
            def handler(req: httpx.Request):
                body = json.loads(req.content)
                m = body.get("method")
                if m == "notifications/initialized":
                    return httpx.Response(202)
                if m == "initialize":
                    res = {"protocolVersion": "2025-03-26", "capabilities": {}, "serverInfo": {"name": "t", "version": "1"}}
                elif m == "tools/list":
                    res = {"tools": [{"name": "mizan_pool"}, {"name": "mizan_get_passport"}, {"name": "mizan_status"}]}
                else:
                    name = body["params"]["name"]
                    assert name not in {"mizan_check", "mizan_issue_key"}
                    payload = {"day": "2026-12-03", "count": 0, "questions": [], "message": "No pool is published."} if name == "mizan_pool" else (
                        {"agent_id": "calibrated-assistant", "record": "no record yet", "api_key": "mzk_LEAK"} if name == "mizan_get_passport" else
                        {"keys_issued_external": 1, "external_agents_with_predictions": 0})
                    res = {"content": [{"type": "text", "text": json.dumps(payload)}]}
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": res})
            mcp_handler_local = handler
        else:
            mcp_handler_local = mcp_handler
        return McpClient(transport=httpx.MockTransport(mcp_handler_local), retries=0)
    from calibrated_assistant.config import Config
    app = create_app(cfg=Config(use_memory=True, memory_path=str(tmp_path / "m.sqlite3"), out_dir=str(tmp_path / "runs")),
                     model=_Scripted(), memory=mem, mcp_factory=factory, runs_dir=tmp_path / "runs")
    return TestClient(app)


def test_index_and_no_docs(tmp_path):
    c = _app(tmp_path)
    r = c.get("/")
    assert r.status_code == 200 and "calibrated" in r.text
    assert "mizan_check" not in r.text and "mizan_key" not in r.text and "submit-pool" not in r.text
    assert c.get("/docs").status_code == 404
    assert c.get("/openapi.json").status_code == 404


def test_ask_returns_seven_steps_and_strips_secrets(tmp_path):
    c = _app(tmp_path)
    # a non-tool statement so the scripted model is used (and its raw api_key must vanish)
    r = c.post("/api/ask", json={"statement": "The capital of Australia is Sydney."})
    assert r.status_code == 200
    body = r.json()
    assert body["answer"] in {"yes", "no", "idk"}
    assert 0 <= body["confidence"] <= 1
    assert len(body["steps"]) == 7
    assert [s["id"] for s in body["steps"]] == [
        "perceive", "working_memory", "long_term_memory", "plan", "reason", "metacognition", "reflect"]
    blob = json.dumps(body)
    assert "mzk_" not in blob and "api_key" not in blob and "SHOULDBEGONE" not in blob


def test_ask_tool_path(tmp_path):
    c = _app(tmp_path)
    r = c.post("/api/ask", json={"statement": "The number 91 is prime."}).json()
    assert r["answer"] == "no" and r["source"] == "tool" and r["confidence"] == 0.98


def test_memory_and_results(tmp_path):
    c = _app(tmp_path)
    mem = c.get("/api/memory").json()
    assert mem["episodes"][0]["statement"].startswith("The capital")
    assert mem["categories"][0]["category"] == "geography"
    res = c.get("/api/results").json()
    assert res["runs"][0]["score"]["brier"] == 0.0007
    detail = c.get("/api/results/demo-practice").json()
    assert detail["items"][0]["answer"] == "yes"
    assert c.get("/api/results/../demo-practice").status_code in (400, 404)
    assert c.get("/api/results/nope").status_code == 404


def test_pool_and_passport_are_read_only_and_redacted(tmp_path):
    c = _app(tmp_path)
    pool = c.get("/api/pool").json()
    assert pool["published"] is False and pool["count"] == 0
    passport = c.get("/api/passport").json()
    assert passport["agent_id"] == "calibrated-assistant"
    blob = json.dumps(passport)
    assert "mzk_" not in blob and "LEAK" not in blob and "api_key" not in blob


def test_no_ledger_routes(tmp_path):
    c = _app(tmp_path)
    for path in ("/api/submit", "/api/issue-key", "/api/check", "/api/register"):
        assert c.post(path).status_code == 404
        assert c.get(path).status_code == 404


def test_sanitize_and_steps_helpers():
    assert "mzk_" not in json.dumps(sanitize({"api_key": "mzk_abc", "note": "ok mzk_abc end"}))
    steps = thought_to_steps({"statement": "s", "percept": {"category": "science", "risk_flags": []},
                              "memory_note": "n", "plan": {"action": "reason", "why": "w"},
                              "first": {"answer": "yes", "confidence": 0.8, "raw": "HIDE"},
                              "first_source": "model",
                              "final": {"answer": "yes", "confidence": 0.7, "trace": ["t"]}})
    assert len(steps) == 7 and "HIDE" not in json.dumps(steps)


def test_ui_refuses_non_localhost():
    from calibrated_assistant.web import run_ui
    with pytest.raises(SystemExit):
        run_ui(host="0.0.0.0", port=9)
