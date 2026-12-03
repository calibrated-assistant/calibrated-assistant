"""MODULE 7 - REFLECTION (learning after the outcome is known - "sleep consolidation").

Once the truth about a batch of answers is known, reflection (a) writes each outcome into
long-term memory and (b) produces a short lesson: per category, how confident we were vs how
often we were right, and what calibration factor memory will now apply.
"""
from __future__ import annotations

from .memory import Memory


def reflect(memory: Memory, thoughts: dict[str, dict], truths: dict[str, bool], probs: dict[str, float], *,
            source: str) -> dict:
    """thoughts: qid -> cognition state; truths: qid -> bool; probs: qid -> p_true submitted."""
    before = {s.category: s for s in memory.all_category_stats()}
    for qid, t in thoughts.items():
        if qid not in truths:
            continue
        f = t["final"]
        memory.record(source=source, qid=qid, statement=t["statement"], category=t["percept"]["category"],
                      answer=f["answer"], confidence=f["confidence"], p_true=probs[qid], truth=truths[qid],
                      method=t.get("first_source", ""))
    lessons = []
    for st in memory.all_category_stats():
        cal = memory.calibration_for(st.category)
        lessons.append({"category": st.category, "n": st.n, "hit_rate": round(st.hit_rate, 3),
                        "mean_confidence": round(st.mean_confidence, 3), "mean_brier": round(st.mean_brier, 4),
                        "calibration": cal.basis, "factor": round(cal.factor, 3)})
    return {"source": source, "recorded": sum(1 for q in thoughts if q in truths), "lessons": lessons,
            "categories_before": sorted(before)}
