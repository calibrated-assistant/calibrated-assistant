"""MODULE 6 - METACOGNITION (thinking about one's own thinking).

This is the heart of calibration. Reasoning produces a first answer; metacognition asks
"how much should I trust that?" and sets the FINAL confidence and the final yes/no/IDK.
It is a pipeline of small, separately visible steps, each logged in a trace:

  1. critique      a second, skeptical look at the answer (LLM). If the two passes DISAGREE on
                   yes/no, that is real uncertainty -> abstain (IDK). Otherwise the lower of the
                   two confidences is kept (self-consistency: trust the more doubtful pass).
  2. risk cap      statements with warning signs (absolute words, superlatives...) are capped
  3. memory shrink confidence is shrunk by the factor learned from past outcomes in this category
  4. abstain rule  if the final confidence is below the threshold, say IDK instead of betting

Tool-verified answers (proved by computation) skip steps 1-3.
Data-driven answers (source="data": a probability estimated from fresh public data) skip the LLM critique
(there is no model opinion to second-guess), but they ALWAYS get the risk cap (a forecast is never "certain"),
the memory shrink and the abstain rule.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .memory import Memory
from .models import Answer, Model
from .percept import Percept

RISKY_FLAGS = {"absolute_wording", "superlative"}


@dataclass
class Decision:
    answer: str
    confidence: float
    trace: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)


SOFT_CAP = 0.75     # cap for weak sources: Wikipedia pageviews and the model's own memory with no source behind it
_WEAK_HOSTS = ("wikimedia.org", "wikipedia.org")


def weak_source(source: str, source_url: str = "") -> str | None:
    """Why this answer rests on a weak source (and gets the 0.75 cap), or None."""
    if source == "model":
        return "model memory, no source"
    if source == "data":
        from urllib.parse import urlsplit
        host = (urlsplit(source_url or "").hostname or "").lower()
        if any(host == h or host.endswith("." + h) for h in _WEAK_HOSTS):
            return "Wikipedia"
    return None


def metacognize(percept: Percept, first: Answer, *, source: str, model: Model, memory: Memory | None,
                critique: bool = True, risky_cap: float = 0.95, idk_threshold: float = 0.55,
                min_n: int = 5, soft_cap: float = SOFT_CAP, source_url: str = "") -> Decision:
    ans, conf = first.answer, first.confidence
    d = Decision(ans, conf, [f"first answer: {ans} @ {conf:.2f} (source={source})"])
    if source == "tool":
        d.trace.append("tool-verified: skip critique, risk cap and memory shrink")
        return d
    if ans == "idk":
        d.trace.append("already abstaining")
        return d

    if critique and source != "data":
        c = model.critique(percept.statement, first, percept.risk_flags)
        d.failures += c.failures if c is not first else first.failures
        if c is not first and not c.failures:
            d.trace.append(f"critique: {c.answer} @ {c.confidence:.2f} - {c.rationale or 'no doubt stated'}")
            if c.answer != ans:
                d.trace.append(f"the two passes disagree ({ans} vs {c.answer}) -> IDK")
                d.answer, d.confidence = "idk", 0.5
                return d
            conf = min(conf, c.confidence)
        else:
            d.trace.append("critique: unavailable, kept first answer")
    if ans == "idk":
        d.answer, d.confidence = "idk", 0.5
        return d

    weak = weak_source(source, source_url)
    if weak and conf > soft_cap:
        d.trace.append(f"weak-source cap ({weak}): {conf:.2f} capped to {soft_cap:.2f}")
        conf = soft_cap
    if source == "data" and conf > risky_cap:
        d.trace.append(f"forecast cap: a forecast is never certain -> {conf:.2f} capped to {risky_cap:.2f}")
        conf = risky_cap
    elif RISKY_FLAGS & set(percept.risk_flags) and conf > risky_cap:
        d.trace.append(f"risk cap: flags {sorted(RISKY_FLAGS & set(percept.risk_flags))} -> {conf:.2f} capped to {risky_cap:.2f}")
        conf = risky_cap

    if memory is not None:
        cal = memory.calibration_for(percept.category, min_n=min_n)
        new = 0.5 + (conf - 0.5) * cal.factor
        d.trace.append(f"memory: {cal.basis}; {conf:.2f} -> {new:.2f}")
        conf = new

    if conf < idk_threshold:
        d.trace.append(f"abstain rule: {conf:.2f} < {idk_threshold:.2f} -> IDK")
        d.answer, d.confidence = "idk", 0.5
        return d
    d.answer, d.confidence = ans, conf
    d.trace.append(f"final: {ans} @ {conf:.2f}")
    return d
