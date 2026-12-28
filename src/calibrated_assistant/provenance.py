"""Find where a piece of text came from before it is reused (toolkit batch 1, Allan's request 28 Dec 2026).

`find_origin(snippet, records)` scores every record (a library chunk, a memory file, a note, a chat message, a work
file) by word-shingle overlap with the snippet and returns the best matches OLDEST FIRST, so the first hit is the
earliest place the text appears: its original. Numbers in the snippet that are not in the origin are listed, because a
reused text whose numbers drifted is the mistake this tool exists to catch.

Standard library only, no model call.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .language_tools import _norm_ar, numbers

SHINGLE = 3
MIN_SCORE = 0.35


@dataclass
class Record:
    kind: str          # library | memory | note | chat | work_file
    ref: str           # title / path / thread id
    text: str
    date: str = ""     # ISO date or "" when unknown (unknown sorts last)


@dataclass
class Origin:
    record: Record
    score: float
    excerpt: str
    numbers_changed: list[str] = field(default_factory=list)


def _words(text: str) -> list[str]:
    return re.findall(r"[A-Za-z0-9\u0600-\u06ff]+", _norm_ar(text))


def _shingles(words: list[str], n: int = SHINGLE) -> set[tuple[str, ...]]:
    if len(words) < n:
        return {tuple(words)} if words else set()
    return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}


def _excerpt(text: str, words: list[str], width: int = 220) -> str:
    low = _norm_ar(text)
    for w in words[:6]:
        i = low.find(w)
        if i != -1:
            s = max(0, i - 40)
            return (("…" if s else "") + text[s:s + width].strip() + ("…" if s + width < len(text) else ""))
    return text[:width].strip()


def find_origin(snippet: str, records: list[Record], *, k: int = 3, min_score: float = MIN_SCORE) -> list[Origin]:
    words = _words(snippet)
    sh = _shingles(words)
    if not sh:
        return []
    want = set(numbers(snippet))
    hits: list[Origin] = []
    for r in records:
        rs = _shingles(_words(r.text))
        if not rs:
            continue
        score = len(sh & rs) / len(sh)
        if score >= min_score:
            changed = sorted(want - set(numbers(r.text)))
            hits.append(Origin(r, round(score, 2), _excerpt(r.text, words), changed))
    hits.sort(key=lambda o: (-o.score,))
    best = hits[:max(k * 3, k)]
    best.sort(key=lambda o: (o.record.date or "9999", -o.score))     # oldest first: the original
    return best[:k]


def render(origins: list[Origin], lang: str = "ar") -> str:
    if not origins:
        return ("ما لقيت أصل لهالنص بمكتبتك ولا ذاكرتك ولا محادثاتك. لا تعيد استعماله كأنه موثّق."
                if lang == "ar" else "No origin found in your library, memory or chats. Do not reuse it as sourced.")
    out = ["أقدم مكان لقيت فيه النص هو الأصل:" if lang == "ar" else "The oldest match is the original:"]
    for i, o in enumerate(origins, 1):
        r = o.record
        d = r.date or ("تاريخ مش معروف" if lang == "ar" else "date unknown")
        out.append(f"{i}) {r.kind}: {r.ref} — {d} — تطابق {int(o.score * 100)}٪" if lang == "ar"
                   else f"{i}) {r.kind}: {r.ref} — {d} — match {int(o.score * 100)}%")
        out.append(f"   «{o.excerpt}»")
        if o.numbers_changed:
            out.append(("   ⚠️ أرقام بنصك مش موجودة بهالأصل: " if lang == "ar" else "   ⚠️ Numbers not in this origin: ")
                       + "، ".join(o.numbers_changed))
    return "\n".join(out)
