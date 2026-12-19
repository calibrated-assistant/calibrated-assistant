"""«أعد الجواب بالقالب» reformats the LAST answer's sources; it does not run a new search.

19 Dec 2026: asked to redo an answer in a template, Othman searched again with the instruction as the query,
pulled unrelated lessons (fraction simplification, subset sums) and invented the missing items.
"""
from __future__ import annotations

import re

from .friend import norm

_REPHRASE = re.compile(
    r"^(لو سمحت |طيب |يلا )?(اعد|عيد|رجع|اعيد|اكتب)( لي| ي)? ?(نفس )?(ال)?(جواب|جوابك|رد|صياغه|كتابه|كتابته|ترتيب|"
    r"تنسيق)|بالقالب|نفس الجواب|نفس المعلومات|"
    r"\b(rewrite|rephrase|reformat|redo) (it|that|the answer|your answer)\b|\bsame answer\b",
    re.I)


def is_rephrase(text: str) -> bool:
    return bool(_REPHRASE.search(norm(text)))


class LastAnswer:
    """The previous library question and the excerpts it used (kept in memory for one chat)."""

    def __init__(self):
        self.question: str = ""
        self.hits: list = []

    def remember(self, question: str, hits: list) -> None:
        if hits:
            self.question, self.hits = question, list(hits)

    def available(self) -> bool:
        return bool(self.question and self.hits)

    def combined(self, instruction: str) -> str:
        """The question the model sees: the original one plus the new formatting instruction."""
        return f"{self.question}\n\n(أعد الجواب على نفس السؤال، بنفس المصادر، بهالطريقة: {instruction})"
