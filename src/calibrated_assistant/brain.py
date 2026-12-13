"""The COGNITION graph: how the assistant thinks about ONE statement.

          +-----------+    +--------+    +---------+
 text --> | perceive  |--->| recall |--->|  plan   |   (executive / prefrontal)
          +-----------+    +--------+    +----+----+
                                              |
                  +---------------------------+-------------------------+
                  | "lookup"                  | "reason"                | "abstain"
             +----v----+   conclusive?    +----v----+                    |
             | lookup  |----- no -------->| reason  |                    |
             +----+----+                  +----+----+                    |
                  | yes                        |                         |
                  +----------------------------+-------------------------+
   (a pool question that names a public source takes a 4th branch: plan -> forecast -> metacognize,
    where "forecast" reads fresh public data; if it cannot, the answer is IDK)
                                               |
                                        +------v-------+
                                        | metacognize  |  -> final yes / no / IDK + confidence
                                        +--------------+

LEARNING NOTE: `add_conditional_edges` is how LangGraph branches: a router function looks at the
state and returns the NAME of the next node. Working memory = this graph's state dict.
"""
from __future__ import annotations

from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from .memory import Memory
from .metacog import metacognize
from .models import Answer, Model
from .forecast import Unsupported, estimate
from .percept import perceive
from .planner import make_plan
from .tools import ToolResult
from .webtool import FetchError, PublicFetcher


class Thought(TypedDict, total=False):
    """WORKING MEMORY (module 2): everything the assistant is 'holding in mind' for one statement."""
    statement: str
    source: dict         # optional: {"resolution_url": ..., "resolution_rule": ...} for pool questions
    topic: str | None
    percept: dict
    memory_note: str
    plan: dict
    tool: dict
    first: dict          # the reasoner's first answer
    first_source: str    # "model" | "tool" | "data" | "abstain"
    forecast: dict       # the public-data estimate (P(yes), summary, details) when the forecast tool ran
    fetch_log: list      # every public GET made for this statement (url, time, status, bytes)
    final: dict          # metacognition's decision (answer, confidence, trace)
    failures: list[str]


def build_cognition(model: Model, memory: Memory | None, *, critique: bool = True, risky_cap: float = 0.95,
                    idk_threshold: float = 0.55, min_n: int = 5, recall_exact: bool = False,
                    cited_cap: float = 0.90, memory_cap: float = 0.80, tool_verified_cap: float = 0.95,
                    fetcher_factory=PublicFetcher, now=None):
    # keep rich objects out of the (JSON-saved) state: closures hold them
    objs: dict = {}

    def perceive_node(s: Thought) -> Thought:
        p = perceive(s["statement"], s.get("topic"))
        objs["percept"] = p
        return {"percept": p.to_dict(), "failures": []}

    def recall_node(s: Thought) -> Thought:
        if memory is None:
            return {"memory_note": "memory disabled"}
        cal = memory.calibration_for(objs["percept"].category, min_n=min_n)
        note = f"calibration: {cal.basis}"
        if recall_exact and (row := memory.recall_exact(s["statement"])):
            note += f"; seen before, truth was {bool(row['truth'])} (recall_exact is ON)"
        return {"memory_note": note}

    def plan_node(s: Thought) -> Thought:
        plan, tool = make_plan(objs["percept"], memory=memory, model_is_stub=model.is_stub, min_n=min_n,
                               source=s.get("source"))
        objs["tool"] = tool
        return {"plan": plan.to_dict(),
                "tool": {"tool": tool.tool, "verdict": tool.verdict, "evidence": tool.evidence}}

    def route_plan(s: Thought) -> str:
        return {"forecast": "forecast", "lookup": "lookup", "reason": "reason",
                "abstain": "metacognize"}[s["plan"]["action"]]

    def forecast_node(s: Thought) -> Thought:
        """Read fresh public data (GET only, allowlisted hosts) and turn it into P(yes). Any problem -> IDK."""
        src = s.get("source") or {}
        fx = fetcher_factory()
        try:
            est = estimate(s["statement"], src.get("resolution_url", ""), fx,
                           resolution_rule=src.get("resolution_rule", ""), now=now)
        except (Unsupported, FetchError) as e:
            why = f"public data unavailable: {e}"
            return {"first": {"answer": "idk", "confidence": 0.5, "rationale": why}, "first_source": "abstain",
                    "forecast": {"error": str(e)}, "fetch_log": list(fx.log), "failures": list(s.get("failures", [])) + [why]}
        finally:
            fx.close()
        p = est.p_yes
        ans, conf = ("yes", p) if p >= 0.5 else ("no", 1.0 - p)
        return {"first": {"answer": ans, "confidence": conf, "rationale": est.summary}, "first_source": "data",
                "forecast": est.to_dict(), "fetch_log": list(fx.log)}

    def lookup_node(s: Thought) -> Thought:
        t: ToolResult = objs["tool"]
        if t.verdict is None:
            return {}
        # the claim is true iff the tool proved it true
        return {"first": {"answer": "yes" if t.verdict else "no", "confidence": 1.0, "rationale": t.evidence},
                "first_source": "tool"}

    def route_lookup(s: Thought) -> str:
        return "metacognize" if s.get("first_source") == "tool" else "reason"

    def reason_node(s: Thought) -> Thought:
        p = objs["percept"]
        ctx = f"category={p.category}; warning signs={', '.join(p.risk_flags) or 'none'}"
        a = model.answer(s["statement"], ctx)
        first = {"answer": a.answer, "confidence": a.confidence, "rationale": a.rationale, "raw": a.raw,
                 "status": getattr(a, "status", "answered")}
        out = {"first": first, "first_source": "model", "failures": list(s.get("failures", [])) + a.failures}
        if first["status"] == "error_after_retries":
            out["answer_status"] = "error_after_retries"
        return out

    def metacog_node(s: Thought) -> Thought:
        src = s.get("first_source") or "abstain"
        f = s.get("first") or {"answer": "idk", "confidence": 0.5, "rationale": s["plan"]["why"]}
        first = Answer(f.get("answer") or "", f.get("confidence") or 0.0, rationale=f.get("rationale", ""),
                       status=f.get("status") or s.get("answer_status") or "answered")
        d = metacognize(objs["percept"], first, source=src, model=model, memory=memory, critique=critique,
                        risky_cap=risky_cap, idk_threshold=idk_threshold, min_n=min_n,
                        cited_cap=cited_cap, memory_cap=memory_cap, tool_cap=tool_verified_cap,
                        source_url=(s.get("source") or {}).get("resolution_url", ""))
        return {"final": {"answer": d.answer, "confidence": d.confidence, "trace": d.trace, "status": d.status,
                          "reason": d.reason},
                "first_source": src, "failures": list(s.get("failures", [])) + d.failures}

    g = StateGraph(Thought)
    for name, fn in [("perceive", perceive_node), ("recall", recall_node), ("plan", plan_node),
                     ("forecast", forecast_node), ("lookup", lookup_node), ("reason", reason_node), ("metacognize", metacog_node)]:
        g.add_node(name, fn)
    g.add_edge(START, "perceive")
    g.add_edge("perceive", "recall")
    g.add_edge("recall", "plan")
    g.add_conditional_edges("plan", route_plan, {"forecast": "forecast", "lookup": "lookup", "reason": "reason",
                                                 "metacognize": "metacognize"})
    g.add_edge("forecast", "metacognize")
    g.add_conditional_edges("lookup", route_lookup, {"metacognize": "metacognize", "reason": "reason"})
    g.add_edge("reason", "metacognize")
    g.add_edge("metacognize", END)
    return g.compile()
