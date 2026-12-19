"""Weak, off-topic hits never reach the answer: only hits close to the best one are kept."""
from __future__ import annotations

from calibrated_assistant.books import Hit
from calibrated_assistant.retrieve import relevance_floor


def _h(i, score):
    return Hit(f"b{i}", f"T{i}", "§1", "x", score, 0, "file")


def test_drops_far_weaker_hits():
    out = relevance_floor([_h(1, 10.0), _h(2, 6.0), _h(3, 2.0)])
    assert [h.book_id for h in out] == ["b1", "b2"]


def test_best_hit_always_stays():
    assert len(relevance_floor([_h(1, 0.4)])) == 1


def test_empty_and_zero_scores():
    assert relevance_floor([]) == []
    assert len(relevance_floor([_h(1, 0.0), _h(2, 0.0)])) == 2
