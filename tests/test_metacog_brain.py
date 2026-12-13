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
    assert meta("Canberra is the capital.", Answer("yes", 0.99), scripted(critic=("yes", 0.8))).confidence == 0.80   # model memory: 0.80 cap


def test_critique_disagreement_means_idk(scripted):
    d = meta("Canberra is the capital.", Answer("yes", 0.99), scripted(critic=("no", 0.9)))
    assert (d.answer, d.confidence) == ("idk", 0.5)
    assert any("disagree" in t for t in d.trace)


def test_risk_cap(scripted):
    d = meta("Humans use only 10% of the brain.", Answer("no", 0.99), scripted(), critique=False, soft_cap=1.0)
    assert d.confidence == 0.95
    d = meta("Canberra is the capital.", Answer("yes", 0.99), scripted(), critique=False, soft_cap=1.0)
    assert d.confidence == 0.95   # no flags: risk cap does not bind, the hard cap 0.95 does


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
    assert d.confidence == 0.95 and m.critiqued == [] and any("tool-verified" in t for t in d.trace)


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
    assert out["final"]["confidence"] == 0.80          # model memory with no source: capped at 0.80


def test_cognition_abstains_with_stub():
    from calibrated_assistant.models import StubModel
    out = build_cognition(StubModel(), None).invoke({"statement": "Canberra is the capital."})
    assert out["plan"]["action"] == "abstain" and out["final"]["answer"] == "idk"


def test_evidence_caps_by_source(scripted):
    from calibrated_assistant.metacog import evidence_cap
    assert evidence_cap("model") == (0.80, "model memory, no source")
    assert evidence_cap("data", "https://wikimedia.org/api/rest_v1/metrics/pageviews/x")[0] == 0.90
    assert evidence_cap("data", "https://en.wikipedia.org/wiki/X")[0] == 0.90   # Wikipedia is a cited source
    assert evidence_cap("data", "https://api.coingecko.com/x") == (0.90, "cited source")
    d = meta("Will views be at least 10?", Answer("yes", 0.99), scripted(), critique=False, source="data",
             source_url="https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/a/b/C/daily/20261201/20261201")
    assert d.confidence == 0.90 and d.status == "answered" and any("cited source" in t for t in d.trace)
    d = meta("Will BTC be at least 10?", Answer("yes", 0.99), scripted(), critique=False, source="data",
             source_url="https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd")
    assert d.confidence == 0.90          # cited-source cap 0.90, tighter than the 0.95 forecast ceiling
    d = meta("Canberra is the capital.", Answer("yes", 0.99), scripted(), critique=False, source="model")
    assert d.confidence == 0.80 and d.status == "answered"
    d = meta("Will views be at least 10?", Answer("yes", 0.56), scripted(), critique=False, source="model")
    assert d.answer == "yes" and d.confidence == 0.56 and d.status == "answered"   # IDK threshold stays 0.55
    assert evidence_cap("tool") == (0.95, "tool-verified")
    d = meta("x", Answer("yes", 1.0), scripted(), critique=False, source="tool")
    assert d.confidence == 0.95 and d.status == "answered"     # tool-verified cap = hard cap 0.95
    d = meta("x", Answer("idk", 0.5), scripted(), critique=False, source="model")
    assert d.status == "honest_idk"
