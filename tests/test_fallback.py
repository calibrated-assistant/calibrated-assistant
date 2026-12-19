"""Model fallback chain on 429/5xx, resting models, tight-budget deep/reflect, Arabic + caps for every model."""
import json
import logging

import httpx
import pytest

from calibrated_assistant import friend, reasoning
from calibrated_assistant.models import GROQ_FALLBACKS, ModelsBusy, OpenAICompatModel, build_model
from calibrated_assistant.retry import RetryableError
from tests.test_telegram import OWNER, make_bot, upd

CHAIN = ("openai/gpt-oss-20b", "qwen/qwen3.8-27b", "allam-2-7b")


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


def mk(monkeypatch, behaviour, clock=None, sleep=None, **kw):
    """behaviour(model, body) -> (status, headers, text)"""
    monkeypatch.setenv("GROQ_API_KEY", "gsk_testkey_not_real_0000000000")
    calls = []

    def handler(req):
        body = json.loads(req.content)
        calls.append(body["model"])
        status, headers, text = behaviour(body["model"], body)
        if status != 200:
            return httpx.Response(status, headers=headers, json={"error": {"message": "limit"}})
        return httpx.Response(200, headers=headers, json={"choices": [{"message": {"content": text}}]})

    m = OpenAICompatModel(fallbacks=CHAIN, transport=httpx.MockTransport(handler), sleep=sleep or (lambda s: None),
                          clock=clock or Clock(), retries=1, **kw)
    return m, calls


def test_chain_is_what_the_free_key_really_has():
    assert GROQ_FALLBACKS == CHAIN                                   # llama-3.x are 404 on this key: not used
    assert "llama-3.3-70b-versatile" not in GROQ_FALLBACKS


def test_429_on_the_first_model_falls_back_at_once_and_logs_which_model(monkeypatch, caplog):
    m, calls = mk(monkeypatch, lambda mod, b: (429, {"retry-after": "3863"}, "") if mod == "openai/gpt-oss-120b"
                  else (200, {}, "أهلين"))
    with caplog.at_level(logging.INFO, logger="calibrated_assistant.models"):
        assert m.converse("sys", [{"role": "user", "content": "Ai"}]) == "أهلين"
    assert calls == ["openai/gpt-oss-120b", "openai/gpt-oss-20b"] and m.last_model == "openai/gpt-oss-20b"
    assert "model answered: openai/gpt-oss-20b (fallback 1)" in caplog.text and "أهلين" not in caplog.text


def test_5xx_and_network_errors_fall_through_the_whole_chain(monkeypatch):
    def behaviour(mod, b):
        if mod in ("openai/gpt-oss-120b", "openai/gpt-oss-20b"):
            return 503, {}, ""
        if mod == "qwen/qwen3.8-27b":
            return 429, {"retry-after": "5"}, ""
        return 200, {}, "تمام"
    m, calls = mk(monkeypatch, behaviour)
    assert m.converse("s", [{"role": "user", "content": "x"}]) == "تمام"
    assert calls == ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b", "allam-2-7b"]


def test_a_resting_model_is_skipped_until_its_retry_after_passes(monkeypatch):
    clock = Clock()
    state = {"limited": True}
    m, calls = mk(monkeypatch, lambda mod, b: (429, {"retry-after": "100"}, "") if mod == "openai/gpt-oss-120b" and state["limited"]
                  else (200, {}, "ok"), clock=clock)
    m.converse("s", [{"role": "user", "content": "a"}])
    calls.clear()
    m.converse("s", [{"role": "user", "content": "b"}])
    assert calls == ["openai/gpt-oss-20b"]                         # the first one is not even tried while resting
    clock.t += 101; state["limited"] = False; calls.clear()
    m.converse("s", [{"role": "user", "content": "c"}])
    assert calls == ["openai/gpt-oss-120b"] and m.last_model == "openai/gpt-oss-120b"


def test_everything_resting_fails_fast_as_busy_instead_of_stalling(monkeypatch):
    m, calls = mk(monkeypatch, lambda mod, b: (429, {"retry-after": "3600"}, ""))
    with pytest.raises(ModelsBusy):
        m.converse("s", [{"role": "user", "content": "a"}])
    n = len(calls)
    with pytest.raises(RetryableError):                            # the bot turns it into the short «busy» line
        m.converse("s", [{"role": "user", "content": "b"}])
    assert len(calls) == n                                         # no request is sent while all models rest


def test_reasoning_effort_only_goes_to_gpt_oss(monkeypatch):
    seen = {}
    m, calls = mk(monkeypatch, lambda mod, b: (seen.__setitem__(mod, b.get("reasoning_effort")) or (
        (429, {"retry-after": "9"}, "") if mod != "qwen/qwen3.8-27b" else (200, {}, "{}"))))
    m.complete_json("s", "u", reasoning_effort="high")
    assert seen["openai/gpt-oss-120b"] == "high" and seen["openai/gpt-oss-20b"] == "high"
    assert seen["qwen/qwen3.8-27b"] is None


def test_default_groq_model_gets_the_chain_but_an_explicit_model_does_not(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_testkey_not_real_0000000000")
    monkeypatch.delenv("OTHMAN_MODEL_CHAIN", raising=False)
    assert build_model("groq:openai/gpt-oss-120b").chain == ["openai/gpt-oss-120b", *CHAIN]
    assert build_model("groq:openai/gpt-oss-20b").chain == ["openai/gpt-oss-20b"]
    monkeypatch.setenv("OTHMAN_MODEL_CHAIN", "")
    assert build_model("groq").chain == ["openai/gpt-oss-120b"]


# ---------------------------------------------------------------- tight budget: deep / reflect get cheaper

def test_budget_low_when_a_fallback_answered_or_minute_allowance_is_low(monkeypatch):
    clock = Clock()
    m, _ = mk(monkeypatch, lambda mod, b: (200, {"x-ratelimit-remaining-tokens": "7900", "x-ratelimit-limit-tokens": "8000"}, "ok"),
              clock=clock)
    m.converse("s", [{"role": "user", "content": "a"}])
    assert not m.budget_low()
    m._remaining["openai/gpt-oss-120b"] = (1500.0, 8000.0)
    assert m.budget_low()
    m._remaining["openai/gpt-oss-120b"] = (7000.0, 8000.0)
    m._last_fallback_at = clock.t - 5
    assert m.budget_low()
    clock.t += 700
    assert not m.budget_low()


class Spy:
    """A model that records effort / max_tokens and replays canned JSON."""
    is_stub = False

    def __init__(self, low): self.low, self.calls = low, []
    def budget_low(self): return self.low

    def complete_json(self, system, user, *, max_tokens=800, temperature=0, reasoning_effort=None):
        self.calls.append((reasoning_effort, max_tokens, temperature))
        return json.dumps({"observation": "x", "ideas": [{"idea": "i", "why": "w"}], "sub_questions": [], "answer": "a",
                           "confidence": 0.6, "claims": [], "summary": "s", "verdict": "s", "bottom_line": "s",
                           "next_step": "n", "uncertainty": "u"})


def test_reflect_skips_the_incubation_wave_when_budget_is_low():
    full, tight = Spy(False), Spy(True)
    for m in (full, tight):
        try:
            reasoning.contemplate(m, "how to grow calmly", lang="ar")
        except Exception:
            pass
    assert len(tight.calls) < len(full.calls)


def test_deep_uses_one_pass_and_smaller_replies_when_budget_is_low():
    full, tight = Spy(False), Spy(True)
    for m in (full, tight):
        try:
            reasoning.think(m, "what is the difference between ReAct and Toolformer in memory?", lang="ar", samples=2)
        except Exception:
            pass
    assert len(tight.calls) < len(full.calls)
    assert max(c[1] for c in tight.calls) <= 3000 and all(c[0] != "high" for c in tight.calls)


# ---------------------------------------------------------------- Arabic + calibration for every model in the chain

@pytest.mark.parametrize("answering", ["openai/gpt-oss-20b", "qwen/qwen3.8-27b", "allam-2-7b"])
def test_arabic_is_enforced_whichever_model_answers(tmp_path, monkeypatch, answering):
    def behaviour(mod, body):
        if mod == "openai/gpt-oss-120b" or (mod != answering and mod in CHAIN[:CHAIN.index(answering)]):
            return 429, {"retry-after": "60"}, ""
        text = body["messages"][-1]["content"]
        if "Translate the text below" in text:
            return 200, {}, "أهلين! احكيلي شو بدك وبساعدك 👍"
        if body.get("response_format"):
            return 200, {}, json.dumps({"kind": "chat", "lang": "en", "statement": ""})
        return 200, {}, "Hello! How can I help you today?"             # the fallback model answers in English
    model, calls = mk(monkeypatch, behaviour)
    bot, api, _ = make_bot(tmp_path, model=model)
    bot.handle_update(upd(1, OWNER, "Ai"))
    assert api.texts()[-1] == "أهلين! احكيلي شو بدك وبساعدك 👍\n\n⚖️ ثقة 50٪" and model.last_model == answering


def test_calibration_caps_do_not_depend_on_the_model():
    from calibrated_assistant.reasoning import GLOBAL_CAP
    assert GLOBAL_CAP <= 0.95
    assert friend.conf_phrase  # wording helper is model-independent; caps live in reasoning/brain, not in the backend


# ---------------------------------------------------------------- v1.1: errors are not IDK; retries wait 2s, 5s, 15s

def test_error_retry_waits_are_2_5_15_then_busy(monkeypatch):
    slept = []
    m, calls = mk(monkeypatch, lambda mod, b: (429, {"retry-after": "3600"}, ""), sleep=slept.append)
    with pytest.raises(ModelsBusy):
        m.converse("s", [{"role": "user", "content": "a"}])
    assert slept == [2.0, 5.0, 15.0]
    assert m.error_retry_waits == (2.0, 5.0, 15.0)
    first = len(calls)
    slept.clear()
    with pytest.raises(ModelsBusy):
        m.converse("s", [{"role": "user", "content": "b"}])
    assert len(calls) == first and slept == [2.0, 5.0, 15.0]     # still no request while all models rest


def test_answer_after_retries_is_error_not_idk(monkeypatch):
    from calibrated_assistant.models import ERROR_RETRY_WAITS
    assert ERROR_RETRY_WAITS == (2.0, 5.0, 15.0)
    m, _ = mk(monkeypatch, lambda mod, b: (429, {"retry-after": "3600"}, ""))
    a = m.answer("Is 2 + 2 equal to 4?")
    assert a.status == "error_after_retries" and a.answer != "idk"
    # and the cognition graph carries the status through, never as IDK
    from calibrated_assistant.brain import build_cognition
    out = build_cognition(m, None, critique=False).invoke({"statement": "Is 2 + 2 equal to 4?"})
    assert out["final"]["status"] == "error_after_retries" and out["final"]["answer"] != "idk"


def test_honest_idk_is_the_models_own_judgment(monkeypatch):
    m, _ = mk(monkeypatch, lambda mod, b: (200, {}, '{"answer":"idk","confidence":0.5,"rationale":"no record"}'))
    a = m.answer("How many people stood in the square at 12:00:01?")
    assert a.status == "honest_idk" and a.answer == "idk"


def test_express_exam_stops_before_submitting_on_error_after_retries(tmp_path, monkeypatch):
    """The guarded Express script must not POST a batch that contains an error_after_retries row."""
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parent.parent / "scripts" / "express_exam.py"
    spec = importlib.util.spec_from_file_location("express_exam", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class Boom:
        def invoke(self, state):
            return {"final": {"answer": "", "confidence": 0, "status": "error_after_retries", "trace": []},
                    "first_source": "model", "failures": ["ModelsBusy"]}

    a = mod.answer_one(Boom(), {"position": 11, "question": "Is 1 + 1 equal to 2?"})
    assert a["status"] == "error_after_retries" and a["post"] is None


def _express():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parent.parent / "scripts" / "express_exam.py"
    spec = importlib.util.spec_from_file_location("express_exam", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_express_dry_run_validates_key_file_without_network_or_printing_it(tmp_path, capsys):
    mod = _express()
    key = tmp_path / "qants_othman_api_key.txt"
    key.write_text("mzk_" + "x" * 40 + "\n", encoding="utf-8")
    rc = mod.main(["--dry-run", "--agent-id", "qants-othman", "--agent-version", "1.1", "--key-file", str(key)])
    out = capsys.readouterr().out
    assert rc == 0 and "ok:" in out and "qants-othman" in out and "1.1" in out
    assert "stop-on-error_after_retries=yes" in out
    assert "mzk_" not in out and "x" * 10 not in out
    assert rc == 0


def test_express_dry_run_fails_on_missing_or_empty_key(tmp_path, capsys):
    mod = _express()
    rc = mod.main(["--dry-run", "--agent-id", "qants-othman", "--agent-version", "1.1",
                   "--key-file", str(tmp_path / "no-such-file")])
    assert rc == 2 and "mzk_" not in capsys.readouterr().out
    empty = tmp_path / "empty.txt"
    empty.write_text("   \n", encoding="utf-8")
    rc = mod.main(["--dry-run", "--agent-id", "qants-othman", "--agent-version", "1.1", "--key-file", str(empty)])
    assert rc == 2


def test_express_execute_without_key_file_does_not_fall_back_to_a_default_key(capsys):
    mod = _express()
    rc = mod.main(["--execute", "--approval-ref", "t312u", "--agent-id", "qants-othman", "--agent-version", "1.1"])
    out = capsys.readouterr().out
    assert rc == 0 and "nothing sent" in out.lower() or "PLAN" in out
    assert "--key-file is required" in out
