import json

import httpx
import pytest

from calibrated_assistant.graph import build_graph, to_probability
from calibrated_assistant.memory import Memory
from calibrated_assistant.mcp_client import McpClient, ToolNotAllowed
from calibrated_assistant.models import OpenAICompatModel, StubModel, parse_answer

QS = [{"id": f"q{i:02d}", "statement": f"s{i}"} for i in range(1, 11)]


def fake_server(calls):
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        m = body["method"]
        if m == "notifications/initialized":
            return httpx.Response(202)
        calls.append((m, body.get("params", {}).get("name"), body.get("params", {}).get("arguments")))
        if m == "initialize":
            res = {"protocolVersion": "2025-03-26", "capabilities": {}}
        elif m == "tools/list":
            res = {"tools": [{"name": "mizan_try"}, {"name": "mizan_status"}, {"name": "mizan_check"}]}
        else:
            name = body["params"]["name"]
            payload = {"questions": QS} if name == "mizan_try" and not body["params"]["arguments"] else (
                {"score": {"brier": 0.25}} if name == "mizan_try" else {"external_agents_with_predictions": 0})
            res = {"content": [{"type": "text", "text": json.dumps(payload)}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id"), "result": res})
    return httpx.MockTransport(handler)


def test_to_probability():
    assert to_probability("yes", 0.9) == 0.9
    assert to_probability("no", 0.9) == pytest.approx(0.1)
    assert to_probability("idk", 0.9) == 0.5
    assert to_probability("yes", 1.0) == 0.95 and to_probability("no", 1.0) == 0.05   # hard band 0.05..0.95


def test_parse_answer():
    assert parse_answer('{"answer":"Yes","confidence":0.8}') == ("yes", 0.8, "")
    assert parse_answer('{"answer":"idk","confidence":0.9}') == ("idk", 0.5, "")
    assert parse_answer('{"answer":"no","confidence":0.2,"rationale":"r"}') == ("no", 0.5, "r")  # floor at 0.5
    for bad in ["", "nope", '{"answer":"maybe"}', '{"answer":"yes","confidence":2}']:
        with pytest.raises(Exception):
            parse_answer(bad)


def test_forbidden_tools_never_callable():
    c = McpClient(transport=fake_server([]))
    for t in ("mizan_check", "mizan_issue_key", "anything_else"):
        with pytest.raises(ToolNotAllowed):
            c.call_tool(t)


def test_graph_dry_run_does_not_submit():
    calls = []
    c = McpClient(transport=fake_server(calls))
    out = build_graph(c, StubModel()).invoke({"dry_run": True})
    assert out["result"] is None
    assert sum(1 for m, n, a in calls if n == "mizan_try" and a) == 0
    assert set(out["probs"].values()) == {0.5}
    assert out["reflection"] is None


def test_graph_submits_once_and_never_calls_ledger():
    calls = []
    c = McpClient(transport=fake_server(calls))
    out = build_graph(c, StubModel()).invoke({"dry_run": False})
    submits = [a for m, n, a in calls if n == "mizan_try" and a]
    assert len(submits) == 1 and submits[0]["agent_name"] == "Othman"
    assert not any(n in ("mizan_check", "mizan_issue_key") for m, n, a in calls)
    assert out["result"]["score"]["brier"] == 0.25


def test_model_failure_is_error_after_retries_not_idk(monkeypatch):
    monkeypatch.setenv("TEST_KEY", "x")
    t = httpx.MockTransport(lambda r: httpx.Response(200, json={"choices": [{"message": {"content": "garbage"}}]}))
    m = OpenAICompatModel(api_key_env="TEST_KEY", transport=t)
    a = m.answer("s")
    assert a.status == "error_after_retries" and a.answer != "idk" and a.failures


def test_full_session_with_reflection_writes_memory(scripted):
    """End to end with a fake server that returns a scored review: memory must learn from the outcome."""
    calls = []
    inner = fake_server(calls)

    def handler(req):
        body = json.loads(req.content)
        if body["method"] == "tools/call" and body["params"]["name"] == "mizan_try" and body["params"]["arguments"]:
            res = {"score": {"brier": 0.1}, "run_id": "rX",
                   "review": [{"id": q["id"], "truth": i % 2 == 0} for i, q in enumerate(QS)]}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"],
                                             "result": {"content": [{"type": "text", "text": json.dumps(res)}]}})
        return inner.handle_request(req)

    mem = Memory()
    c = McpClient(transport=httpx.MockTransport(handler))
    out = build_graph(c, scripted(first=("yes", 0.9), critic=("yes", 0.9)), mem).invoke({"dry_run": False})
    assert out["reflection"]["recorded"] == 10
    assert mem.stats(None).n == 10 and mem.stats(None).hits == 5
