import io
import json
import logging
import os
import subprocess
import sys

import httpx
import pytest
from starlette.testclient import TestClient

from calibrated_assistant import mcp_server as ms
from calibrated_assistant.config import Config
from calibrated_assistant.memory import Memory
from calibrated_assistant.models import Answer, StubModel
from calibrated_assistant.webtool import PublicFetcher

TOKEN = "t" * 20 + "K" * 20 + "9"      # a made-up 41-char token, nothing real


class LlmFake:
    is_stub = False
    name = "fake-llm"

    def __init__(self, first=("yes", 0.9), rationale="because reasons"):
        self.first, self.rationale = first, rationale

    def answer(self, statement, context=""):
        return Answer(self.first[0], self.first[1], rationale=self.rationale)

    def critique(self, statement, first, flags):
        return first


class McpFake:
    calls = []

    def __init__(self, pool=None, passport=None):
        self._pool = pool or {"day": "2026-12-05", "questions": []}
        self._passport = passport or {}

    def initialize(self):
        return {}

    def call_tool(self, name, arguments=None, **kw):
        McpFake.calls.append(name)
        return self._pool if name == "mizan_pool" else self._passport

    def close(self):
        pass


def bad_fetcher():
    return PublicFetcher(transport=httpx.MockTransport(lambda r: httpx.Response(500)), retries=0, sleep=lambda s: None)


def make(model=None, mcp=None, memory=None, limits=None, fetcher=bad_fetcher, *, allow_write=True,
         library=None, notes=None, audit=None, sources_root=None):
    cfg = Config(use_memory=False, critique=False)
    svc = ms.OthmanService(cfg, model or LlmFake(), memory, mcp_factory=lambda: mcp or McpFake(), fetcher_factory=fetcher,
                           now=__import__('datetime').datetime(2026, 12, 4, 12, tzinfo=__import__('datetime').timezone.utc),
                           library=library, notes=notes, audit=audit, sources_root=sources_root, allow_write=allow_write)
    return ms.McpDispatcher(svc, limits, allow_write=allow_write), svc


def rpc(d, method, params=None, id_=1):
    msg = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        msg["params"] = params
    return d.handle(msg)


def call(d, name, args=None):
    r = rpc(d, "tools/call", {"name": name, "arguments": args or {}})["result"]
    return r["isError"], json.loads(r["content"][0]["text"]), r


# ------------------------------------------------------------------ protocol

def test_initialize_negotiates_and_declares_only_tools():
    d, _ = make()
    r = rpc(d, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "claude"}})["result"]
    assert r["protocolVersion"] == "2025-06-18" and list(r["capabilities"]) == ["tools"] and r["serverInfo"]["name"] == "othman"
    assert rpc(d, "initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"] == ms.SUPPORTED_PROTOCOLS[0]
    assert "idk" in r["instructions"]


def test_notifications_and_responses_get_no_reply_and_unknown_methods_error():
    d, _ = make()
    assert d.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert d.handle({"jsonrpc": "2.0", "id": 5, "result": {}}) is None
    assert rpc(d, "nope")["error"]["code"] == -32601
    assert d.handle("garbage")["error"]["code"] == -32600
    assert rpc(d, "ping")["result"] == {}
    assert rpc(d, "prompts/list")["result"] == {"prompts": []}
    assert rpc(d, "tools/call", {"name": "mizan_check", "arguments": {}})["error"]["code"] == -32602


READ_NAMES = {"othman_ask", "othman_pool_preview", "othman_passport", "othman_memory", "othman_about", "othman_analyze", "othman_inspire", "othman_task_list", "othman_task_status"}
WRITE_NAMES = {"othman_add_source", "othman_list_sources", "othman_remove_source", "othman_remember", "othman_update_memory", "othman_forget", "othman_task_add", "othman_task_cancel"}


def test_tool_list_stdio_includes_write_tools_http_does_not():
    d, _ = make(allow_write=True)
    tools = rpc(d, "tools/list")["result"]["tools"]
    assert {t["name"] for t in tools} == READ_NAMES | WRITE_NAMES
    for t in tools:
        assert t["inputSchema"]["type"] == "object"
        blob = json.dumps(t).lower()
        assert not any(w in blob for w in ("api_key", "submit_answer", "mizan_check", "issue_key", "mizan_submit"))
        if t["name"] == "othman_add_source":
            assert "teach othman a field" in t["description"].lower()
    d2, _ = make(allow_write=False)
    tools2 = rpc(d2, "tools/list")["result"]["tools"]
    assert {t["name"] for t in tools2} == READ_NAMES
    for t in tools2:
        assert t["annotations"]["readOnlyHint"] is True and t["annotations"]["destructiveHint"] is False


# ------------------------------------------------------------------ tools

def test_ask_returns_answer_confidence_evidence_and_trace():
    d, _ = make(LlmFake(("yes", 0.9)))
    err, out, raw = call(d, "othman_ask", {"statement": "Venus is hotter than Mercury."})
    assert not err and out["answer"] == "yes" and 0.5 < out["confidence"] <= 0.95 and out["evidence"] == "because reasons"
    assert out["idk_threshold"] == 0.55 and out["trace"] and raw["structuredContent"]["answer"] == "yes"


def test_ask_says_idk_below_threshold_with_null_confidence_and_a_lean():
    d, _ = make(LlmFake(("yes", 0.52)))
    err, out, _ = call(d, "othman_ask", {"statement": "Something will happen tomorrow."})
    assert not err and out["answer"] == "idk" and out["confidence"] is None and out["lean"]["answer"] == "yes"


def test_ask_validates_arguments_and_refuses_hosts_off_the_allowlist():
    d, _ = make()
    assert call(d, "othman_ask", {"statement": "x"})[0] is True
    assert call(d, "othman_ask", {})[0] is True
    err, out, _ = call(d, "othman_ask", {"statement": "Price will be above 5 at 2026-12-06.", "resolution_url": "https://qants.fyi/v1/pool/x"})
    assert err and "refused" in out["error"] and "qants.fyi" not in out["error"].split("Allowed hosts:")[1]
    err, _, _ = call(d, "othman_ask", {"statement": "Price will be above 5 at 2026-12-06.", "resolution_url": "http://api.github.com/x"})
    assert err


def test_ask_with_an_unreadable_public_source_is_idk_and_logs_the_fetch():
    d, _ = make()
    err, out, _ = call(d, "othman_ask", {"statement": "Will npm downloads of webpack on 2026-12-06 be at least 5500000?",
                                         "resolution_url": "https://api.npmjs.org/downloads/point/2026-12-06:2026-12-06/webpack"})
    assert not err and out["answer"] == "idk" and out["fetch_log"] and out["fetch_log"][0]["url"].startswith("https://api.npmjs.org/")
    assert out["failures"]


def test_stub_model_is_flagged_and_still_answers_calculations():
    d, _ = make(StubModel())
    err, out, _ = call(d, "othman_ask", {"statement": "91 is a prime number."})
    assert out["answer"] == "no" and out["source"] == "tool" and "note" in out
    err, out, _ = call(d, "othman_ask", {"statement": "The moon is made of cheese."})
    assert out["answer"] == "idk"


def test_output_is_scrubbed_of_secret_shaped_strings():
    fake = "mzk_" + "ab12" * 8
    d, _ = make(LlmFake(("yes", 0.9), rationale=f"leaked {fake} and 123456789:{'A' * 35}"))
    err, out, raw = call(d, "othman_ask", {"statement": "Venus is hotter than Mercury."})
    assert fake not in raw["content"][0]["text"] and ("A" * 35) not in raw["content"][0]["text"]


def test_pool_preview_is_a_dry_run_that_only_reads():
    McpFake.calls = []
    pool = {"day": "2026-12-05", "questions": [{"question_id": "q1", "question": "Will it?", "status": "open",
            "resolution_url": "https://example.com/x", "resolution_rule": "r"}]}
    d, _ = make(mcp=McpFake(pool=pool))
    err, out, _ = call(d, "othman_pool_preview")
    assert not err and out["dry_run"] is True and out["submitted"] is False and out["questions"][0]["answer"] == "idk"
    err, one, _ = call(d, "othman_pool_preview", {"question": 1})
    assert one["question"]["number"] == 1 and "trace" in one["question"]
    assert call(d, "othman_pool_preview", {"question": 9})[0] is True
    assert call(d, "othman_pool_preview", {"question": "a"})[0] is True
    assert set(McpFake.calls) == {"mizan_pool"}


def test_passport_is_compact_and_memory_reports_calibration():
    passport = {"current_version": "0.2.0", "current": {"status": "no record yet", "overall": {"submitted": 5, "resolved": 0, "min_for_rated": 50, "brier": None},
                "categories": {"x": "huge"}}}
    mem = Memory(":memory:")
    mem.record(source="t", statement="s", category="science", answer="yes", confidence=0.9, p_true=0.9, truth=True, method="model")
    d, _ = make(mcp=McpFake(passport=passport), memory=mem)
    err, p, _ = call(d, "othman_passport")
    assert p["version"] == "0.2.0" and p["submitted"] == 5 and p["passport_url"].startswith("https://qants.fyi/passport/") and "categories" not in p
    err, m, _ = call(d, "othman_memory")
    assert m["resolved_answers"] == 1 and m["categories"][0]["category"] == "science"
    err, a, _ = call(d, "othman_about")
    assert a["writes_enabled"] is True and "submit answers to the Mizan ledger" in a["cannot"]
    assert "api.github.com" in a["public_hosts_read"] and "qants.fyi" not in a["public_hosts_read"]


def test_rate_limit_turns_into_a_tool_error_not_a_crash():
    t = [0.0]
    d, _ = make(limits={"expensive": ms.SlidingWindow([(2, 60)], lambda: t[0]), "cheap": ms.SlidingWindow([(5, 60)], lambda: t[0])})
    for _ in range(2):
        assert not call(d, "othman_ask", {"statement": "Venus is hotter than Mercury."})[0]
    err, out, _ = call(d, "othman_ask", {"statement": "Venus is hotter than Mercury."})
    assert err and "rate limit" in out["error"]
    t[0] = 61
    assert not call(d, "othman_ask", {"statement": "Venus is hotter than Mercury."})[0]


def test_internal_errors_do_not_leak_details():
    d, svc = make()
    svc.ask = lambda args: (_ for _ in ()).throw(RuntimeError("secret path /home/box/.secrets/x"))
    err, out, _ = call(d, "othman_ask", {"statement": "Venus is hotter than Mercury."})
    assert err and "/home/box" not in json.dumps(out) and "RuntimeError" in out["error"]


# ------------------------------------------------------------------ stdio

def test_stdio_loop_speaks_newline_delimited_json_only():
    d, _ = make()
    lines = "\n".join([json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}),
                       json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}), "", "not json",
                       json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})]) + "\n"
    out = io.StringIO()
    ms.serve_stdio(d, io.StringIO(lines), out)
    msgs = [json.loads(x) for x in out.getvalue().splitlines()]
    assert [m.get("id") for m in msgs] == [1, None, 2] and msgs[1]["error"]["code"] == -32700
    assert len(msgs[2]["result"]["tools"]) == 17


def test_stdio_subprocess_end_to_end_with_the_stub_model(tmp_path):
    env = {**os.environ, "CALIBRATED_ASSISTANT_MODEL": "stub", "OTHMAN_MEMORY": str(tmp_path / "m.sqlite3"), "PYTHONPATH": "src",
           "OTHMAN_DATA_DIR": str(tmp_path / "data"), "OTHMAN_SYNC": "off"}
    for k in ("GROQ_API_KEY", "OTHMAN_SYNC_TOKEN", "OTHMAN_SYNC_REPO", "OTHMAN_SYNC_DIR",
              "OTHMAN_BOOKS", "OTHMAN_SOURCES_DIR", "OTHMAN_NOTES"):
        env.pop(k, None)
    reqs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "othman_ask", "arguments": {"statement": "97 is a prime number."}}}]
    p = subprocess.run([sys.executable, "-m", "calibrated_assistant.mcp_server"], input="\n".join(map(json.dumps, reqs)) + "\n",
                       capture_output=True, text=True, env=env, timeout=60)
    out = [json.loads(x) for x in p.stdout.splitlines()]          # every stdout line must be JSON
    assert [m["id"] for m in out] == [1, 2, 3]
    ans = json.loads(out[2]["result"]["content"][0]["text"])
    assert ans["answer"] == "yes" and ans["source"] == "tool"
    assert "Traceback" not in p.stderr


# ------------------------------------------------------------------ Streamable HTTP

def http_client(**kw):
    d, svc = make(allow_write=False)  # remote HTTP: writes off unless flagged
    app = ms.create_http_app(d, token=TOKEN, **kw)
    return TestClient(app), d


INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}


def test_http_secret_path_and_bearer_both_work():
    c, _ = http_client()
    r = c.post(f"/mcp/{TOKEN}", json=INIT)
    assert r.status_code == 200 and r.json()["result"]["serverInfo"]["name"] == "othman" and TOKEN not in r.text
    r = c.post("/mcp", json=INIT, headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200
    r = c.post(f"/mcp/{TOKEN}", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert len(r.json()["result"]["tools"]) == 9


def test_http_rejects_bad_credentials_without_revealing_anything():
    c, _ = http_client()
    assert c.post("/mcp/wrong-token", json=INIT).status_code == 404
    assert c.post("/mcp", json=INIT).status_code == 401
    r = c.post("/mcp", json=INIT, headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    assert c.get("/healthz").json() == {"ok": True}


def test_http_failed_attempts_are_throttled_per_client():
    c, _ = http_client()
    codes = [c.post("/mcp/bad", json=INIT).status_code for _ in range(12)]
    assert codes[:10] == [404] * 10 and codes[10] == 429
    # even the right token is then limited from that client? no: only wrong guesses are counted
    assert c.post(f"/mcp/{TOKEN}", json=INIT).status_code == 200


def test_http_transport_rules():
    c, _ = http_client()
    p = f"/mcp/{TOKEN}"
    assert c.get(p).status_code == 405 and c.delete(p).status_code == 405
    assert c.post(p, json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    assert c.post(p, json=INIT, headers={"Origin": "https://evil.example"}).status_code == 403
    assert c.post(p, json=INIT, headers={"MCP-Protocol-Version": "1999-01-01"}).status_code == 400
    assert c.post(p, content=b"{not json").status_code == 400
    assert c.post(p, content=b"x" * (ms.MAX_BODY_BYTES + 10)).status_code == 413
    batch = c.post(p, json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"jsonrpc": "2.0", "method": "notifications/initialized"}])
    assert batch.status_code == 200 and len(batch.json()) == 1
    c2, _ = http_client(allowed_origins=["https://good.example"])
    assert c2.post(p, json=INIT, headers={"Origin": "https://good.example/"}).status_code == 200


def test_http_overall_rate_limit():
    c, _ = http_client()
    codes = [c.post(f"/mcp/{TOKEN}", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code for _ in range(125)]
    assert codes.count(429) >= 5 and codes[0] == 200


def test_http_requires_a_long_token():
    d, _ = make()
    with pytest.raises(ValueError):
        ms.create_http_app(d, token="short")


def test_http_tool_call_over_the_wire():
    c, _ = http_client()
    r = c.post(f"/mcp/{TOKEN}", json={"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                      "params": {"name": "othman_ask", "arguments": {"statement": "Venus is hotter than Mercury."}}})
    out = json.loads(r.json()["result"]["content"][0]["text"])
    assert out["answer"] == "yes" and TOKEN not in r.text


def test_token_mask_filter_hides_the_token_in_logs():
    log = logging.getLogger("masktest")
    rec = log.makeRecord("masktest", logging.ERROR, __file__, 1, f"GET /mcp/{TOKEN} failed", (), None)
    assert ms.TokenMaskFilter(TOKEN).filter(rec) and TOKEN not in rec.getMessage()


def test_main_http_without_a_token_exits_cleanly(monkeypatch, capsys):
    monkeypatch.delenv("OTHMAN_MCP_TOKEN", raising=False)
    monkeypatch.setenv("CALIBRATED_ASSISTANT_MODEL", "stub")
    monkeypatch.setenv("OTHMAN_MEMORY", ":memory:")
    assert ms.main(["--http"]) == 2
    assert "OTHMAN_MCP_TOKEN" in capsys.readouterr().err
