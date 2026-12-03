import pytest

from calibrated_assistant.brain import build_cognition
from calibrated_assistant.memory import Memory
from calibrated_assistant.metacog import metacognize
from calibrated_assistant.models import Answer
from calibrated_assistant.percept import perceive


def meta(statement, first, model, memory=None, **kw):
    return metacognize(perceive(statement), first, source="model", model=model, memory=memory, **kw)


def test_critique_agreement_keeps_lower_confidence(scripted):
    m = scripted(critic=("yes", 0.8))
    d = meta("Canberra is the capital.", Answer("yes", 0.99), m)
    assert (d.answer, d.confidence) == ("yes", 0.8)


def test_critique_disagreement_means_idk(scripted):
    d = meta("Canberra is the capital.", Answer("yes", 0.99), scripted(critic=("no", 0.9)))
    assert (d.answer, d.confidence) == ("idk", 0.5)
    assert any("disagree" in t for t in d.trace)


def test_risk_cap(scripted):
    d = meta("Humans use only 10% of the brain.", Answer("no", 0.99), scripted(), critique=False)
    assert d.confidence == 0.95
    d = meta("Canberra is the capital.", Answer("yes", 0.99), scripted(), critique=False)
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
    assert out["final"]["confidence"] == 0.9


def test_cognition_abstains_with_stub():
    from calibrated_assistant.models import StubModel
    out = build_cognition(StubModel(), None).invoke({"statement": "Canberra is the capital."})
    assert out["plan"]["action"] == "abstain" and out["final"]["answer"] == "idk"
