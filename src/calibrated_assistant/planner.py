"""MODULE 4 - EXECUTIVE PLANNER (the "prefrontal cortex").

The prefrontal cortex does not know the answers; it decides HOW to think: answer from
knowledge, use a tool, or admit you shouldn't bet. Our planner picks one of:

  "forecast" - the question names a public data source (a Mizan pool question) -> read it and estimate
  "lookup"   - the statement is a calculation/fixed fact a tool can verify  -> use the tools
  "reason"   - ask the language model
  "abstain"  - don't even try (say IDK)

Rules (all visible and testable, in order):
  0. The question names a public source (resolution_url)  -> forecast (look at the data, not at memory of the world;
                                                             if the data cannot be read the answer is IDK, never a guess)
  1. A tool hint exists                                  -> lookup (cheaper and more reliable than guessing)
  2. No usable model (stub)                              -> abstain (honest: nothing to reason with)
  3. Memory says this category is a coin flip for us     -> abstain (don't bet where you have no skill)
  4. Otherwise                                           -> reason
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

from .memory import Memory
from .percept import Percept
from .tools import ToolResult, verify

COIN_FLIP_HIT_RATE = 0.55


@dataclass
class Plan:
    action: str   # forecast | lookup | reason | abstain
    why: str

    def to_dict(self) -> dict:
        return asdict(self)


def make_plan(percept: Percept, *, memory: Memory | None, model_is_stub: bool, min_n: int = 5,
              source: dict | None = None) -> tuple[Plan, ToolResult]:
    if source and source.get("resolution_url"):
        from urllib.parse import urlsplit
        host = urlsplit(source["resolution_url"]).hostname or "?"
        return Plan("forecast", f"the question names a public source ({host}); read its current data"), ToolResult(None)
    tool = verify(percept.statement)  # cheap, deterministic: peek to see if a tool applies
    if tool.verdict is not None:
        return Plan("lookup", f"tool '{tool.tool}' can verify this statement"), tool
    if model_is_stub:
        return Plan("abstain", "no real model available to reason with"), tool
    if memory is not None:
        st = memory.stats(percept.category)
        if st.n >= max(min_n, 8) and (st.hits + 1) / (st.n + 2) < COIN_FLIP_HIT_RATE:
            return Plan("abstain", f"memory: only {st.hits}/{st.n} correct in category {percept.category}"), tool
    return Plan("reason", "no tool applies; answer from knowledge"), tool
