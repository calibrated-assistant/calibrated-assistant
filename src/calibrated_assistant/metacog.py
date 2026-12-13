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

from .calibration import HARD_CAP
from . import cutoff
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
    status: str = "answered"   # answered | honest_idk | error_after_retries
    reason: str = ""           # why it is IDK when that matters to the wording, e.g. "post_cutoff"


# Evidence caps (v1.1): confidence never exceeds the cap that matches how the answer was produced.
CITED_CAP = 0.90      # a cited public source (Wikipedia, CoinGecko, npm, ECB, ...): the source is named
MEMORY_CAP = 0.80     # the model's own memory, with no source behind it
TOOL_CAP = HARD_CAP   # 0.95: a verified computation can still misread the question; never above the hard cap
# The IDK threshold stays 0.55 (config). The wording/forecast ceiling (risky_cap, default 0.95) is kept but
# is looser than the cited and memory caps, so it does not bind unless those caps are raised.


def evidence_cap(source: str, source_url: str = "", *, cited_cap: float = CITED_CAP,
                 memory_cap: float = MEMORY_CAP, tool_cap: float = TOOL_CAP) -> tuple[float | None, str]:
    """The confidence cap that applies, and a short reason. None = no evidence cap."""
    if source == "tool":
        return tool_cap, "tool-verified"
    if source == "model":
        return memory_cap, "model memory, no source"
    if source == "data":
        return cited_cap, "cited source"
    return None, ""


# Kept as a name so older tests/imports do not break; Wikipedia is a cited source (0.90), not a weak one.
SOFT_CAP = MEMORY_CAP


def weak_source(source: str, source_url: str = "") -> str | None:
    """Deprecated alias: why an evidence cap applies, or None for tool-verified answers."""
    cap, why = evidence_cap(source, source_url)
    return why or None


def metacognize(percept: Percept, first: Answer, *, source: str, model: Model, memory: Memory | None,
                critique: bool = True, risky_cap: float = 0.95, idk_threshold: float = 0.55,
                min_n: int = 5, soft_cap: float | None = None, source_url: str = "",
                cited_cap: float = CITED_CAP, memory_cap: float = MEMORY_CAP,
                tool_cap: float = TOOL_CAP) -> Decision:
    if soft_cap is not None:
        memory_cap = soft_cap          # older callers passed soft_cap for the no-source case
    d = _metacognize(percept, first, source=source, model=model, memory=memory, critique=critique,
                     risky_cap=risky_cap, idk_threshold=idk_threshold, min_n=min_n, source_url=source_url,
                     cited_cap=cited_cap, memory_cap=memory_cap, tool_cap=tool_cap)
    if d.answer in ("yes", "no") and d.confidence > HARD_CAP:          # hard cap, whatever the path or settings
        d.trace.append(f"hard cap: {d.confidence:.2f} capped to {HARD_CAP:.2f}")
        d.confidence = HARD_CAP
    return d


def _metacognize(percept: Percept, first: Answer, *, source: str, model: Model, memory: Memory | None,
                 critique: bool, risky_cap: float, idk_threshold: float, min_n: int, source_url: str,
                 cited_cap: float, memory_cap: float, tool_cap: float) -> Decision:
    if getattr(first, "status", None) == "error_after_retries":
        d = Decision(first.answer or "", first.confidence or 0.0,
                     [f"error_after_retries: the model failed after every retry (not an IDK)"],
                     list(first.failures), status="error_after_retries")
        return d
    ans, conf = first.answer, first.confidence
    d = Decision(ans, conf, [f"first answer: {ans} @ {conf:.2f} (source={source})"])
    if source == "tool":
        d.trace.append("tool-verified: skip critique, risk cap and memory shrink")
        cap, why = evidence_cap(source, source_url, tool_cap=tool_cap)
        if cap is not None and conf > cap:
            d.trace.append(f"evidence cap ({why}): {conf:.2f} capped to {cap:.2f}")
            conf = cap
        d.answer, d.confidence = ans, conf
        d.status = "honest_idk" if ans == "idk" else "answered"
        return d
    if ans == "idk":
        d.trace.append("already abstaining")
        d.status = "honest_idk"
        return d

    reasons = [first.rationale or ""]
    if critique and source != "data":
        c = model.critique(percept.statement, first, percept.risk_flags)
        reasons.append(getattr(c, "rationale", "") or "")
        d.failures += c.failures if c is not first else first.failures
        if c is not first and not c.failures:
            d.trace.append(f"critique: {c.answer} @ {c.confidence:.2f} - {c.rationale or 'no doubt stated'}")
            if c.answer != ans:
                d.trace.append(f"the two passes disagree ({ans} vs {c.answer}) -> IDK")
                d.answer, d.confidence = "idk", 0.5
                d.status = "honest_idk"
                return d
            conf = min(conf, c.confidence)
        else:
            d.trace.append("critique: unavailable, kept first answer")
    if ans == "idk":
        d.answer, d.confidence = "idk", 0.5
        d.status = "honest_idk"
        return d

    if source == "model":
        pc = cutoff.guard(percept.statement, ans, " ".join(reasons))
        if pc:     # a «no» from memory about something that may be newer than the model: not evidence
            d.trace.append(f"post-cutoff guard: {pc} -> IDK (no flat «no» on what may be newer than the model)")
            d.answer, d.confidence, d.status, d.reason = "idk", 0.5, "honest_idk", "post_cutoff"
            return d

    cap, why = evidence_cap(source, source_url, cited_cap=cited_cap, memory_cap=memory_cap, tool_cap=tool_cap)
    if cap is not None and conf > cap:
        d.trace.append(f"evidence cap ({why}): {conf:.2f} capped to {cap:.2f}")
        conf = cap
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
        d.status = "honest_idk"
        return d
    d.answer, d.confidence = ans, conf
    d.status = "answered"
    d.trace.append(f"final: {ans} @ {conf:.2f}")
    return d
