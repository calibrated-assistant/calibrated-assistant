import httpx
import pytest

from calibrated_assistant.config import ConfigError, load_config
from calibrated_assistant.mcp_client import McpClient, McpError
from calibrated_assistant.models import OpenAICompatModel
from calibrated_assistant.report import practice_report
from calibrated_assistant.retry import RetryableError, with_retries
from calibrated_assistant.scoring import accuracy, brier, expected_calibration_error, reliability_bins


def test_with_retries_succeeds_then_gives_up():
    calls, sleeps = [], []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise RetryableError("boom")
        return "ok"

    assert with_retries(flaky, retries=3, sleep=sleeps.append) == "ok" and len(sleeps) == 2
    with pytest.raises(RetryableError):
        with_retries(lambda: (_ for _ in ()).throw(RetryableError("x")), retries=1, sleep=lambda s: None)


def test_retry_after_is_honoured():
    sleeps, n = [], []

    def f():
        n.append(1)
        if len(n) == 1:
            raise RetryableError("429", retry_after=7)

    with_retries(f, retries=1, backoff=0.0, sleep=sleeps.append)
    assert 7 <= sleeps[0] < 7.1


def test_config_defaults_file_env_and_validation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert load_config(None, env={}).model.startswith("groq")  # no path given and no ./config.toml needed
    f = tmp_path / "c.toml"
    f.write_text('[model]\nspec = "stub"\n[brain]\nidk_threshold = 0.6\n')
    c = load_config(f, env={"CALIBRATED_ASSISTANT_USE_MEMORY": "false", "CALIBRATED_ASSISTANT_MIN_N": "9"})
    assert (c.model, c.idk_threshold, c.use_memory, c.min_n) == ("stub", 0.6, False, 9)
    f.write_text("[nope]\nx = 1\n")
    with pytest.raises(ConfigError):
        load_config(f, env={})
    f.write_text("[scoring]\nclamp_lo = 0.7\n")
    with pytest.raises(ConfigError):
        load_config(f, env={})
    with pytest.raises(ConfigError):
        load_config(tmp_path / "missing.toml", env={})


def test_config_rejects_http_url(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('[mcp]\nurl = "http://x"\n')
    with pytest.raises(ConfigError):
        load_config(f, env={})


def test_scoring_math():
    assert brier([0.5] * 4, [True, False, True, False]) == 0.25
    assert brier([1.0, 0.0], [True, False]) == 0
    assert accuracy([0.9, 0.2, 0.5], [True, False, True]) == pytest.approx((1 + 1 + 0.5) / 3)
    bins = reliability_bins([0.95, 0.95, 0.05], [True, False, False])
    assert bins[0].n == 3 and bins[0].hit_rate == pytest.approx(2 / 3)
    assert expected_calibration_error(bins) == pytest.approx(abs(0.95 - 2 / 3))
    with pytest.raises(ValueError):
        brier([], [])


def test_mcp_retries_transient_and_logs_attempts():
    n = []

    def handler(req):
        n.append(1)
        if len(n) < 3:
            return httpx.Response(503)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"tools": []}})

    c = McpClient(transport=httpx.MockTransport(handler), sleep=lambda s: None, backoff=0)
    assert c.list_tools() == [] and len(n) == 3
    assert c.transcript[0]["attempts"] == ["HTTP 503", "HTTP 503", "HTTP 200"]


def test_mcp_gives_up_with_clear_error():
    c = McpClient(transport=httpx.MockTransport(lambda r: httpx.Response(503)), sleep=lambda s: None, retries=1, backoff=0)
    with pytest.raises(McpError):
        c.list_tools()
    assert "error" in c.transcript[0]


def test_mcp_parses_sse_and_rejects_jsonrpc_error():
    sse = 'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"tools":[{"name":"a"}]}}\n\n'
    c = McpClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=sse)))
    assert c.list_tools() == [{"name": "a"}]
    c = McpClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -1}})))
    with pytest.raises(McpError):
        c.list_tools()


def test_submit_is_never_auto_retried():
    n = []

    def handler(req):
        n.append(1)
        return httpx.Response(503)

    c = McpClient(transport=httpx.MockTransport(handler), sleep=lambda s: None, backoff=0)
    with pytest.raises(McpError):
        c.call_tool("mizan_try", {"probabilities": {}}, retry=False)
    assert len(n) == 1


def test_model_retries_429_then_succeeds(monkeypatch):
    monkeypatch.setenv("K", "x")
    n = []

    def handler(req):
        n.append(1)
        if len(n) == 1:
            return httpx.Response(429, headers={"retry-after": "0"}, json={"error": "slow"})
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"answer":"yes","confidence":0.8,"rationale":"r"}'}}]})

    m = OpenAICompatModel(api_key_env="K", transport=httpx.MockTransport(handler), sleep=lambda s: None)
    a = m.answer("s")
    assert (a.answer, a.confidence, a.rationale) == ("yes", 0.8, "r") and not a.failures


def test_api_key_never_in_raw(monkeypatch):
    monkeypatch.setenv("K", "sk-very-secret")
    t = httpx.MockTransport(lambda r: httpx.Response(200, json={"choices": [{"message": {"content": '{"answer":"no","confidence":0.7}'}}]}))
    a = OpenAICompatModel(api_key_env="K", transport=t).answer("s")
    assert "sk-very-secret" not in repr(a)


def test_report_renders_without_result():
    run = {"agent": "a", "agent_version": "0", "model": "m", "model_is_stub": True, "dry_run": True, "failures": [], "thoughts": {}}
    assert "Practice run report" in practice_report(run)


def test_allowlist_blocks_ledger_tools_by_default():
    from calibrated_assistant.mcp_client import ToolNotAllowed
    c = McpClient(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    for t in ("mizan_check", "mizan_issue_key"):
        with pytest.raises(ToolNotAllowed):
            c.call_tool(t)


def test_registration_script_is_guarded(capsys, tmp_path):
    import importlib.util, sys
    spec = importlib.util.spec_from_file_location("reg", "scripts/register_and_check.py")
    reg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reg)
    # no network can happen: patch McpClient to explode if constructed
    reg.McpClient = lambda *a, **k: (_ for _ in ()).throw(AssertionError("network must not be used"))
    assert reg.main(["plan"]) == 0
    assert reg.main(["issue-key"]) == 3                      # no --execute
    assert reg.main(["issue-key", "--execute"]) == 3         # no env guard
    import os
    os.environ[reg.GUARD_ENV] = reg.GUARD_VALUE
    try:
        assert reg.main(["issue-key", "--execute"]) == 3     # no approval ref
    finally:
        del os.environ[reg.GUARD_ENV]
    assert "REFUSED" in capsys.readouterr().err
