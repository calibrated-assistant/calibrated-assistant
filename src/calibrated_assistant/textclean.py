"""Remove repeated lines before text is sent (to the model as excerpts, or to the owner as an answer).

Overlapping chunks repeat their shared lines, and a model sometimes repeats a list item or a whole sentence. A line is
a repeat when its content matches an earlier line after normalisation: case, spaces, tashkeel/alef forms, and a
leading list marker («- », «• », «3. », «٣) ») are ignored, so «1. السؤال غامض» and «- السؤال غامض» count as the
same line. The first occurrence is kept. Blank lines are kept but never more than one in a row. Very short lines
(under MIN_LINE characters of content, e.g. «—» or «OK») and verdict/confidence lines (an arrow at the start, or a
percentage) are never treated as repeats.
"""
from __future__ import annotations

import re

from .books import normalize_ar

MIN_LINE = 8
# per-item verdict / confidence lines repeat on purpose («← صح · ثقة 80٪» under each claim): never removed
_META = re.compile(r"^\s*[←→⬅➡↳]|\d\s*[%٪]")
_MARKER = re.compile(r"^\s*(?:[-*+•·▪●]|\d{1,3}[.)\-]|[\u0660-\u0669]{1,3}[.)\-])\s+")
_PUNCT_END = re.compile(r"[\s.،,;:!؟?]+$")


def line_key(line: str) -> str:
    t = _MARKER.sub("", line or "")
    return _PUNCT_END.sub("", normalize_ar(t))


def dedupe_lines(text: str, seen: set[str] | None = None) -> str:
    """`text` without lines already seen (in this text, or in `seen` when given; `seen` is updated)."""
    if not text:
        return text or ""
    seen = set() if seen is None else seen
    out: list[str] = []
    for line in text.split("\n"):
        key = line_key(line)
        if not key:
            if out and not out[-1].strip():
                continue                      # at most one blank line in a row
            out.append(line)
            continue
        if len(key) >= MIN_LINE and not _META.search(line):
            if key in seen:
                continue
            seen.add(key)
        out.append(line)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out)
