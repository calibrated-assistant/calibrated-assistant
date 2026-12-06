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


# ---------------------------------------------------------------- extra scores used by the offline exam (exam.py)

def log_loss(probs: list[float], outcomes: list[bool], eps: float = 1e-4) -> float:
    """Mean negative log-likelihood of what happened (natural log). A coin flip scores ln 2 = 0.693."""
    import math
    if not probs or len(probs) != len(outcomes):
        raise ValueError("need equally long, non-empty lists")
    tot = 0.0
    for p, o in zip(probs, outcomes):
        p = min(1 - eps, max(eps, p))
        tot += -math.log(p if o else 1 - p)
    return tot / len(probs)


def murphy(probs: list[float], outcomes: list[bool], nbins: int = 10) -> dict:
    """Murphy decomposition of the Brier score: Brier ~= reliability - resolution + uncertainty.

    reliability (lower is better) = how far stated probabilities are from the observed frequency;
    resolution (higher is better) = how much the forecasts separate cases from the base rate;
    uncertainty = base_rate * (1 - base_rate), what no skill at all would face.
    `within_bin` is the small remainder from forecasts that differ inside one bin.
    """
    n = len(probs)
    if not n or n != len(outcomes):
        raise ValueError("need equally long, non-empty lists")
    obar = sum(1 for o in outcomes if o) / n
    groups: dict[int, list[int]] = {}
    for i, p in enumerate(probs):
        groups.setdefault(min(nbins - 1, int(p * nbins)), []).append(i)
    rel = res = 0.0
    for idx in groups.values():
        fk = sum(probs[i] for i in idx) / len(idx)
        ok = sum(1 for i in idx if outcomes[i]) / len(idx)
        rel += len(idx) * (fk - ok) ** 2
        res += len(idx) * (ok - obar) ** 2
    rel, res, unc = rel / n, res / n, obar * (1 - obar)
    b = brier(probs, outcomes)
    return {"brier": b, "reliability": rel, "resolution": res, "uncertainty": unc,
            "within_bin": b - (rel - res + unc), "base_rate": obar, "bins": nbins}


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson interval for a share k/n."""
    import math
    if n <= 0:
        return (0.0, 1.0)
    ph = k / n
    d = 1 + z * z / n
    c = (ph + z * z / (2 * n)) / d
    h = z * math.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def bootstrap_ci(values: list[float], *, reps: int = 2000, seed: int = 0, alpha: float = 0.05) -> tuple[float, float]:
    """Percentile bootstrap interval for the mean of `values` (seeded, so the report is reproducible)."""
    import random
    if not values:
        return (float("nan"), float("nan"))
    rng = random.Random(seed)
    n = len(values)
    means = sorted(sum(values[rng.randrange(n)] for _ in range(n)) / n for _ in range(reps))
    return (means[int(reps * alpha / 2)], means[min(reps - 1, int(reps * (1 - alpha / 2)))])


def sprt(confidences: list[float], correct: list[bool], *, alpha: float = 0.05, beta: float = 0.05) -> dict:
    """Wald's sequential probability ratio test, run one answer at a time and stopped as soon as it is decided.

    H1: the agent's stated confidences are right.  H0: it is guessing (50% on every answer).
    After each answer the log-likelihood ratio moves by ln(c/0.5) when right and ln((1-c)/0.5) when wrong.
    Stop 'accept_h1' above ln((1-beta)/alpha), 'accept_h0' below ln(beta/(1-alpha)).
    """
    import math
    up, down = math.log((1 - beta) / alpha), math.log(beta / (1 - alpha))
    llr = 0.0
    for i, (c, ok) in enumerate(zip(confidences, correct), 1):
        c = min(1 - 1e-6, max(0.5, c))
        llr += math.log(c / 0.5) if ok else math.log((1 - c) / 0.5)
        if llr >= up:
            return {"decision": "accept_h1", "n_used": i, "llr": llr, "upper": up, "lower": down}
        if llr <= down:
            return {"decision": "accept_h0", "n_used": i, "llr": llr, "upper": up, "lower": down}
    return {"decision": "undecided", "n_used": len(confidences), "llr": llr, "upper": up, "lower": down}
