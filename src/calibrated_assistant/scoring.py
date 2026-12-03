"""Scoring maths, written out so you can read it (no numpy needed).

Brier score = mean((p - outcome)^2), where p is the probability you gave that the
statement is TRUE and outcome is 1 (true) or 0 (false). 0 is perfect, 0.25 is what
"50% about everything" scores, and 1 is perfectly confident and always wrong.
"""
from __future__ import annotations

from dataclasses import dataclass


def brier(probs: list[float], outcomes: list[bool]) -> float:
    if not probs or len(probs) != len(outcomes):
        raise ValueError("need equally long, non-empty lists")
    return sum((p - float(o)) ** 2 for p, o in zip(probs, outcomes)) / len(probs)


def accuracy(probs: list[float], outcomes: list[bool]) -> float:
    """Share of items where the side you leaned to (p>0.5) was right. p==0.5 counts as half."""
    score = 0.0
    for p, o in zip(probs, outcomes):
        score += 0.5 if p == 0.5 else float((p > 0.5) == o)
    return score / len(probs)


@dataclass
class Bin:
    lo: float
    hi: float
    n: int
    mean_confidence: float
    hit_rate: float


def reliability_bins(probs: list[float], outcomes: list[bool], edges=(0.5, 0.6, 0.7, 0.8, 0.9, 1.0001)) -> list[Bin]:
    """Group items by confidence in the side you chose; compare confidence with how often you were right."""
    conf = [max(p, 1 - p) for p in probs]
    hit = [(p > 0.5) == o if p != 0.5 else None for p, o in zip(probs, outcomes)]
    bins: list[Bin] = []
    for lo, hi in zip(edges, edges[1:]):
        idx = [i for i, c in enumerate(conf) if lo <= c < hi and hit[i] is not None]
        if idx:
            bins.append(Bin(lo, min(hi, 1.0), len(idx), sum(conf[i] for i in idx) / len(idx),
                            sum(1 for i in idx if hit[i]) / len(idx)))
    return bins


def expected_calibration_error(bins: list[Bin]) -> float:
    n = sum(b.n for b in bins)
    return sum(b.n * abs(b.mean_confidence - b.hit_rate) for b in bins) / n if n else 0.0
