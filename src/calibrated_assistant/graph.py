"""The SESSION graph: one calibration session, start to finish (read LEARN.md first).

LEARNING NOTE - the three LangGraph ideas used here:
  1. STATE: one dict (a TypedDict) that flows through the graph.
  2. NODES: plain Python functions. Each takes the current state and returns a *partial*
     dict; LangGraph merges that into the state.
  3. EDGES: arrows saying which node runs next.

  discover -> status_before -> fetch -> think -> to_probs -> submit -> status_after -> reflect

  discover      MCP initialize + tools/list: what can this server do?
  status_before read-only counters from the service
  fetch         get the 10 practice statements (mizan_try with no arguments = read-only)
  think         run the COGNITION graph (brain.py) once per statement
  to_probs      (answer, confidence) -> probability the statement is TRUE
  submit        send the 10 probabilities to the practice test (skipped with --dry-run)
  status_after  read the counters again
  reflect       learn from the outcome: write it to long-term memory (reflect.py)
"""
from __future__ import annotations

import logging
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from . import DISPLAY_NAME
from .brain import build_cognition
from .calibration import FLOOR, HARD_CAP
from .mcp_client import McpClient
from .memory import Memory
from .models import Model
from .reflect import reflect as reflect_fn

log = logging.getLogger(__name__)
CLAMP_LO, CLAMP_HI = FLOOR, HARD_CAP  # 0.05 / 0.95; config.toml may tighten, never loosen
REQUIRED_TOOLS = {"mizan_try", "mizan_status"}


class State(TypedDict, total=False):
    tools: list[str]
    status_before: dict
    status_after: dict
    questions: list[dict]
    thoughts: dict[str, dict]  # q id -> the cognition graph's final state
    probs: dict[str, float]    # q id -> probability the statement is TRUE
    result: dict | None        # the service's scoring response (None on a dry run)
    reflection: dict | None
    failures: list[str]        # every problem we saw; we keep them, we never hide them
    dry_run: bool


def to_probability(answer: str, confidence: float, lo: float = CLAMP_LO, hi: float = CLAMP_HI) -> float:
    """'yes' at 90% -> p(true)=0.90. 'no' at 90% -> 0.10. 'idk' -> 0.5. Clamped so one miss can't cost everything."""
    p = confidence if answer == "yes" else (1.0 - confidence) if answer == "no" else 0.5
    return min(hi, HARD_CAP, max(lo, FLOOR, p))


def build_graph(mcp: McpClient, model: Model, memory: Memory | None = None, *,
                clamp: tuple[float, float] = (CLAMP_LO, CLAMP_HI), critique: bool = True, risky_cap: float = 0.95,
                idk_threshold: float = 0.55, min_n: int = 5, recall_exact: bool = False):
    brain = build_cognition(model, memory, critique=critique, risky_cap=risky_cap,
                            idk_threshold=idk_threshold, min_n=min_n, recall_exact=recall_exact)

    def discover(s: State) -> State:
        mcp.initialize()
        names = [t["name"] for t in mcp.list_tools()]  # always tools/list before calling anything
        missing = REQUIRED_TOOLS - set(names)
        if missing:
            raise RuntimeError(f"server is missing required tools: {sorted(missing)}")
        return {"tools": names, "failures": []}

    def status_before(s: State) -> State:
        return {"status_before": mcp.call_tool("mizan_status")}

    def fetch(s: State) -> State:
        qs = mcp.call_tool("mizan_try")["questions"]  # no arguments -> returns questions, stores nothing
        if len(qs) != 10:
            raise RuntimeError(f"expected 10 questions, got {len(qs)}")
        return {"questions": qs}

    def think(s: State) -> State:
        thoughts, fails = {}, list(s.get("failures", []))
        for q in s["questions"]:
            t = brain.invoke({"statement": q["statement"], "topic": q.get("topic")})
            thoughts[q["id"]] = t
            fails += [f"{q['id']}: {f}" for f in t.get("failures", [])]
            log.info("%s -> %s @ %.2f (%s)", q["id"], t["final"]["answer"], t["final"]["confidence"], t["first_source"])
        return {"thoughts": thoughts, "failures": fails}

    def to_probs(s: State) -> State:
        probs = {qid: to_probability(t["final"]["answer"], t["final"]["confidence"], *clamp)
                 for qid, t in s["thoughts"].items()}
        if sorted(probs) != [f"q{i:02d}" for i in range(1, 11)]:  # all 10 required by the service
            raise RuntimeError(f"incomplete probabilities: {sorted(probs)}")
        return {"probs": probs}

    def submit(s: State) -> State:
        if s.get("dry_run"):
            return {"result": None}
        res = mcp.call_tool("mizan_try", {"probabilities": s["probs"], "agent_name": DISPLAY_NAME},
                            retry=False)  # stores data: never auto-retry
        return {"result": res}

    def status_after(s: State) -> State:
        return {"status_after": mcp.call_tool("mizan_status")}

    def reflect_node(s: State) -> State:
        res = s.get("result")
        if memory is None or not res:
            return {"reflection": None}
        truths = {r["id"]: bool(r["truth"]) for r in res["review"]}
        return {"reflection": reflect_fn(memory, s["thoughts"], truths, s["probs"],
                                         source=f"mizan_try:{res.get('run_id')}")}

    g = StateGraph(State)
    order = ["discover", "status_before", "fetch", "think", "to_probs", "submit", "status_after", "reflect"]
    fns = dict(discover=discover, status_before=status_before, fetch=fetch, think=think, to_probs=to_probs,
               submit=submit, status_after=status_after, reflect=reflect_node)
    for name in order:
        g.add_node(name, fns[name])
    g.add_edge(START, order[0])
    for a, b in zip(order, order[1:]):
        g.add_edge(a, b)
    g.add_edge(order[-1], END)
    return g.compile()
