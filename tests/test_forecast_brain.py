"""The forecast branch of the cognition graph: data -> confidence, with the IDK threshold and caps intact."""
from datetime import datetime, timezone

import httpx
import pytest

from calibrated_assistant.brain import build_cognition
from calibrated_assistant.planner import make_plan
from calibrated_assistant.percept import perceive
from calibrated_assistant.webtool import PublicFetcher

NOW = datetime(2026, 12, 4, 15, 10, tzinfo=timezone.utc)
Q = "Will the Open-Meteo archive daily maximum 2-metre temperature at 23.5505S, 46.6333W (Sao Paulo, America/Sao_Paulo date 2026-12-05) be at least 27.0 degrees Celsius?"
URL = ("https://archive-api.open-meteo.com/v1/archive?latitude=-23.5505&longitude=-46.6333&start_date=2026-12-05"
       "&end_date=2026-12-05&daily=temperature_2m_max&timezone=America/Sao_Paulo")
SRC = {"resolution_url": URL, "resolution_rule": "..."}


def factory(forecast_value=None, status=200):
    made = []

    def make():
        def h(req):
            if status != 200:
                return httpx.Response(status)
            return httpx.Response(200, json={"daily": {"time": ["2026-12-05"], "temperature_2m_max": [forecast_value]}})
        f = PublicFetcher(transport=httpx.MockTransport(h), sleep=lambda s: None)
        made.append(f)
        return f
    make.made = made
    return make


def run(scripted, value=None, status=200, **kw):
    model = scripted()
    brain = build_cognition(model, None, fetcher_factory=factory(value, status), now=NOW, **kw)
    return brain.invoke({"statement": Q, "source": SRC}), model


def test_planner_picks_forecast_when_the_question_names_a_source():
    p = perceive(Q)
    plan, _ = make_plan(p, memory=None, model_is_stub=True, source=SRC)
    assert plan.action == "forecast" and "open-meteo" in plan.why
    plan2, _ = make_plan(p, memory=None, model_is_stub=True)        # no source: old behaviour (stub -> abstain)
    assert plan2.action == "abstain"


def test_data_gives_a_yes_with_real_confidence_and_never_asks_the_model(scripted):
    out, model = run(scripted, 30.1)
    assert out["plan"]["action"] == "forecast" and out["first_source"] == "data"
    assert out["final"]["answer"] == "yes" and 0.85 < out["final"]["confidence"] <= 0.95
    assert model.asked == [] and model.critiqued == []              # data path: no LLM guess, no LLM critique
    assert out["forecast"]["p_yes"] == pytest.approx(0.934, abs=0.01)
    assert out["fetch_log"][0]["url"].startswith("https://api.open-meteo.com/v1/forecast?") and out["fetch_log"][0]["status"] == 200


def test_data_gives_a_no_when_the_forecast_is_far_below(scripted):
    out, _ = run(scripted, 20.0)
    assert out["final"]["answer"] == "no" and out["final"]["confidence"] == pytest.approx(0.90)


def test_forecast_confidence_is_capped_below_certainty(scripted):
    out, _ = run(scripted, 45.0)                                      # absurdly far: p ~ 1
    assert out["forecast"]["p_yes"] > 0.999
    assert out["final"]["confidence"] == pytest.approx(0.90)          # cited-source cap, tighter than the 0.95 forecast ceiling
    assert any("evidence cap" in t and "cited source" in t for t in out["final"]["trace"])


def test_idk_threshold_still_applies_to_weak_signals(scripted):
    out, _ = run(scripted, 27.1)                                      # right on the line: ~0.52
    assert out["final"]["answer"] == "idk" and out["final"]["confidence"] == 0.5
    assert any("abstain rule" in t for t in out["final"]["trace"])
    out2, _ = run(scripted, 27.1, idk_threshold=0.5)                  # the threshold is honoured, not bypassed
    assert out2["final"]["answer"] == "yes"


@pytest.mark.parametrize("status", [403, 404, 429, 500])
def test_fetch_failure_falls_back_to_idk_and_never_to_a_model_guess(scripted, status):
    out, model = run(scripted, 30.0, status=status)
    assert out["final"]["answer"] == "idk" and out["first_source"] == "abstain"
    assert any("public data unavailable" in f for f in out["failures"])
    assert model.asked == []
    assert out["fetch_log"] and out["fetch_log"][0]["ok"] is False


def test_unsupported_source_falls_back_to_idk_without_any_request(scripted):
    f = factory(30.0)
    model = scripted()
    brain = build_cognition(model, None, fetcher_factory=f, now=NOW)
    out = brain.invoke({"statement": "Will x be at least 5?", "source": {"resolution_url": "https://qants.fyi/internal"}})
    assert out["final"]["answer"] == "idk" and out["fetch_log"] == [] and model.asked == []


def test_questions_without_a_source_keep_the_old_path_and_never_fetch(scripted):
    def boom():
        raise AssertionError("no fetcher may be created for a practice statement")
    model = scripted(first=("no", 0.9))
    brain = build_cognition(model, None, fetcher_factory=boom, now=NOW)
    out = brain.invoke({"statement": "The Great Wall of China is visible to the naked eye from the Moon."})
    assert out["first_source"] == "model" and out["plan"]["action"] == "reason" and "fetch_log" not in out
    out = brain.invoke({"statement": "The remainder when 2^16 is divided by 17 is 1."})
    assert out["first_source"] == "tool"


def test_memory_shrink_still_applies_to_data_answers(scripted, tmp_path):
    from calibrated_assistant.memory import Memory
    m = Memory(str(tmp_path / "m.sqlite3"))
    for i in range(10):   # ten confident, mostly wrong outcomes: the shrink must bite
        m.record(source="t", statement=f"s{i}", category="future_event", answer="yes", confidence=0.95, p_true=0.95,
                 truth=(i < 3), method="data")
    model = scripted()
    out = build_cognition(model, m, fetcher_factory=factory(30.1), now=NOW).invoke({"statement": Q, "source": SRC})
    mem = [t for t in out["final"]["trace"] if t.startswith("memory:")]
    assert mem and "shrink" in mem[0]                                   # data-method outcomes count toward calibration
    assert out["final"]["confidence"] < 0.8
