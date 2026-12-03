"""Offline evaluation on the local probe set (no network, no submission) + the learning experiment.

The experiment answers an honest question: does long-term memory actually help?
  split probes into A (even rows) and B (odd rows)
  1. run on A with EMPTY memory, reflect  -> memory now holds A's outcomes
  2. run on B with that memory            -> "with memory"
  3. run on B with EMPTY memory           -> "baseline"
Compare Brier scores on B. With 48 easy items the difference is usually tiny: we report it as is.
"""
from __future__ import annotations

import logging

from .brain import build_cognition
from .graph import to_probability
from .memory import Memory
from .models import Model
from .probe_data import PROBES
from .reflect import reflect
from .scoring import accuracy, brier, expected_calibration_error, reliability_bins

log = logging.getLogger(__name__)


def run_items(model: Model, items: list[tuple[str, bool, str]], memory: Memory | None, *, label: str,
              clamp=(0.02, 0.98), learn: bool = False, **brain_kw) -> dict:
    brain = build_cognition(model, memory, **brain_kw)
    thoughts, probs, truths, failures = {}, {}, {}, []
    for i, (stmt, truth, cat) in enumerate(items):
        qid = f"{label}{i:02d}"
        t = brain.invoke({"statement": stmt, "topic": None})
        thoughts[qid] = t
        probs[qid] = to_probability(t["final"]["answer"], t["final"]["confidence"], *clamp)
        truths[qid] = truth
        failures += [f"{qid}: {f}" for f in t.get("failures", [])]
        log.info("%s %s -> %s @ %.2f (truth=%s)", qid, stmt[:50], t["final"]["answer"], t["final"]["confidence"], truth)
    ps, os_ = [probs[q] for q in thoughts], [truths[q] for q in thoughts]
    bins = reliability_bins(ps, os_)
    out = {"label": label, "n": len(items), "brier": brier(ps, os_), "accuracy": accuracy(ps, os_),
           "ece": expected_calibration_error(bins),
           "abstained": sum(1 for t in thoughts.values() if t["final"]["answer"] == "idk"),
           "bins": [b.__dict__ for b in bins], "failures": failures, "thoughts": thoughts, "probs": probs,
           "truths": truths, "items": [{"statement": s, "truth": t, "category": c} for s, t, c in items]}
    if learn and memory is not None:
        out["reflection"] = reflect(memory, thoughts, truths, probs, source=f"probe:{label}")
    return out


def learning_experiment(model: Model, *, tmp_dir: str, **brain_kw) -> dict:
    a_items, b_items = PROBES[0::2], PROBES[1::2]
    mem_a = Memory(f"{tmp_dir}/memory_after_A.sqlite3")
    run_a = run_items(model, a_items, mem_a, label="A", learn=True, **brain_kw)
    run_b_mem = run_items(model, b_items, mem_a, label="Bmem", **brain_kw)
    empty = Memory(":memory:")
    run_b_base = run_items(model, b_items, empty, label="Bbase", **brain_kw)
    mem_a.close()
    empty.close()
    return {"A": run_a, "B_with_memory": run_b_mem, "B_baseline": run_b_base}
