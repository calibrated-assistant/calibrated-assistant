"""One hard confidence band for everything Othman says: [0.05, 0.95].

The calibration band is 0.55 (IDK threshold) / 0.95 (cap). 0.95 is a HARD ceiling: no evidence, tool or model
output may push a stated confidence above it (1.0 on a wrong answer is the worst possible score, and a tool can
still misread the question). This module is the single place that number lives; parsing, metacognition, the
probability sent to a ledger, the chat text and the display all clamp through it.
"""
from __future__ import annotations

import re

HARD_CAP = 0.95
FLOOR = 0.05
MIZAN_ALPHA = 0.672               # Bayesian shrinkage calibrator (Othman Week 1: p' = 0.5 + 0.672 * (p - 0.5))
UNRESOLVED_CONFLICT_CAP = 0.70    # Max declared confidence when memory conflicts with library without live check


def clamp_conf(x, lo: float = FLOOR, hi: float = HARD_CAP) -> float:
    """A confidence/probability inside [lo, min(hi, HARD_CAP)]. Non-numbers and NaN become 0.5 (no information)."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return 0.5
    if v != v:                       # NaN
        return 0.5
    return max(max(lo, FLOOR), min(min(hi, HARD_CAP), v))


def calibrate_confidence(x, *, alpha: float = MIZAN_ALPHA, cap: float = HARD_CAP) -> float:
    """Apply Mizan calibrator shrinkage p' = 0.5 + alpha * (p - 0.5), then clamp to [FLOOR, min(cap, HARD_CAP)]."""
    v = clamp_conf(x)
    shrunk = 0.5 + float(alpha) * (v - 0.5)
    return round(clamp_conf(shrunk, hi=cap), 4)


# ---------------------------------------------------------------- confidence numbers inside model-written text

_WORDS = r"(?:نسبة\s+الثقة|الثقة|ثقة|بثقة|confidence|conf\.?)"
_NUM = r"(\d{1,3}(?:[.,]\d+)?)"
_INLINE = re.compile(_WORDS + r"(\s*[:：=]?\s*\**\s*)" + _NUM + r"(\s*[%٪])?", re.I)
_HEADER = re.compile(_WORDS, re.I)
_CELL_NUM = re.compile(r"^(\s*\**\s*)" + _NUM + r"(\s*[%٪])?(\s*\**\s*)$")


def _capped(num: str, pct: str | None) -> str | None:
    """The capped spelling of one number, or None when it is already inside the band (or is not a confidence)."""
    try:
        v = float(num.replace(",", "."))
    except ValueError:
        return None
    if pct or v > 1.0:
        if v > 100:
            return None              # not a percentage
        if v / 100.0 <= HARD_CAP:
            return None
        return str(int(round(HARD_CAP * 100)))
    if v <= HARD_CAP:
        return None
    return f"{HARD_CAP:.2f}"


def _fix_cell(cell: str) -> str:
    m = _CELL_NUM.match(cell)
    if not m:
        return cell
    new = _capped(m.group(2), m.group(3))
    if new is None:
        return cell
    return f"{m.group(1)}{new}{m.group(3) or ''}{m.group(4)}"


def _split_row(line: str) -> list[str] | None:
    s = line.strip()
    if not (s.startswith("|") and s.endswith("|") and s.count("|") >= 3):
        return None
    return s[1:-1].split("|")


def cap_text(text: str) -> str:
    """Rewrite confidence numbers above the cap (0.99, 98%, «ثقة 0.98») to 0.95 / 95.

    Only numbers that are clearly confidences are touched: after a confidence word («ثقة», "confidence"), or in a
    Markdown table column whose header is a confidence word. Other numbers (299,792 km/s, years, ids) stay as they are.
    """
    if not text:
        return text

    def inline(m: re.Match) -> str:
        new = _capped(m.group(2), m.group(3))
        if new is None:
            return m.group(0)
        word = m.group(0)[: m.start(1) - m.start(0)]
        return f"{word}{m.group(1)}{new}{m.group(3) or ''}"

    out, conf_cols = [], None
    for line in text.split("\n"):
        cells = _split_row(line)
        if cells is None:
            conf_cols = None
            out.append(_INLINE.sub(inline, line))
            continue
        if all(re.fullmatch(r"\s*:?-{2,}:?\s*", c) for c in cells):
            out.append(line)
            continue
        if conf_cols is None:                                 # the header row of a new table
            conf_cols = {i for i, c in enumerate(cells) if _HEADER.search(c)}
            out.append(line)
            continue
        fixed = [_fix_cell(c) if i in conf_cols else _INLINE.sub(inline, c) for i, c in enumerate(cells)]
        lead = line[: len(line) - len(line.lstrip())]
        out.append(lead + "|" + "|".join(fixed) + "|")
    return "\n".join(out)
