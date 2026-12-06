import pytest

from calibrated_assistant.brain import build_cognition
from calibrated_assistant.memory import Memory
from calibrated_assistant.metacog import metacognize
from calibrated_assistant.models import Answer
from calibrated_assistant.percept import perceive


def meta(statement, first, model, memory=None, **kw):
    kw.setdefault("source", "model")
    return metacognize(perceive(statement), first, model=model, memory=memory, **kw)


def test_critique_agreement_keeps_lower_confidence(scripted):
    m = scripted(critic=("yes", 0.8))
    d = meta("Canberra is the capital.", Answer("yes", 0.99), m, soft_cap=1.0)
    assert (d.answer, d.confidence) == ("yes", 0.8)
    assert meta("Canberra is the capital.", Answer("yes", 0.99), scripted(critic=("yes", 0.8))).confidence == 0.75   # model memory: 0.75 cap


def test_critique_disagreement_means_idk(scripted):
    d = meta("Canberra is the capital.", Answer("yes", 0.99), scripted(critic=("no", 0.9)))
    assert (d.answer, d.confidence) == ("idk", 0.5)
    assert any("disagree" in t for t in d.trace)


def test_risk_cap(scripted):
    d = meta("Humans use only 10% of the brain.", Answer("no", 0.99), scripted(), critique=False, soft_cap=1.0)
    assert d.confidence == 0.95
    d = meta("Canberra is the capital.", Answer("yes", 0.99), scripted(), critique=False, soft_cap=1.0)
    assert d.confidence == 0.99


def test_memory_shrink_applies(scripted):
    mem = Memory()
    for i in range(10):
        mem.record(source="t", statement=f"s{i}", category="geography", answer="yes", confidence=0.95,
                   p_true=0.95, truth=i < 5, method="model")
    d = meta("The capital of Peru is Lima.", Answer("yes", 0.95), scripted(), memory=mem, critique=False)
    assert 0.5 < d.confidence < 0.7


def test_abstain_threshold(scripted):
    d = meta("Canberra is the capital.", Answer("yes", 0.52), scripted(), critique=False)
    assert d.answer == "idk"


def test_tool_verified_skips_everything(scripted):
    m = scripted()
    d = metacognize(perceive("x"), Answer("yes", 1.0), source="tool", model=m, memory=None)
    assert d.confidence == 1.0 and m.critiqued == []


def test_cognition_routes_tool_without_calling_model(scripted):
    m = scripted()
    out = build_cognition(m, None).invoke({"statement": "The number 91 is prime."})
    assert out["plan"]["action"] == "lookup" and out["first_source"] == "tool"
    assert out["final"]["answer"] == "no" and m.asked == []


def test_cognition_routes_reason_and_passes_context(scripted):
    m = scripted(first=("no", 0.9), critic=("no", 0.9))
    out = build_cognition(m, None).invoke({"statement": "Humans use only about 10% of their brains."})
    assert out["first_source"] == "model" and out["final"]["answer"] == "no"
    assert "absolute_wording" in m.asked[0][1]
    assert out["final"]["confidence"] == 0.75          # model memory with no source: capped at 0.75


def test_cognition_abstains_with_stub():
    from calibrated_assistant.models import StubModel
    out = build_cognition(StubModel(), None).invoke({"statement": "Canberra is the capital."})
    assert out["plan"]["action"] == "abstain" and out["final"]["answer"] == "idk"


def test_weak_source_cap_wikipedia_and_model_memory(scripted):
    from calibrated_assistant.metacog import weak_source
    assert weak_source("model") and weak_source("data", "https://wikimedia.org/api/rest_v1/metrics/pageviews/x")
    assert weak_source("data", "https://en.wikipedia.org/wiki/X") and not weak_source("data", "https://api.coingecko.com/x")
    assert not weak_source("tool")
    d = meta("Will views be at least 10?", Answer("yes", 0.99), scripted(), critique=False, source="data",
             source_url="https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/a/b/C/daily/20261201/20261201")
    assert d.confidence == 0.75 and any("weak-source" in t for t in d.trace)
    d = meta("Will BTC be at least 10?", Answer("yes", 0.99), scripted(), critique=False, source="data",
             source_url="https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd")
    assert d.confidence == 0.95
    d = meta("Will views be at least 10?", Answer("yes", 0.56), scripted(), critique=False, source="model")
    assert d.answer == "yes" and d.confidence == 0.56          # IDK threshold stays 0.55
