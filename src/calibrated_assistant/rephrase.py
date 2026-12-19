"""Rephrase mode: «أعد بالقالب» / «أعد الجواب» re-writes the LAST library answer from the SAME excerpts.

Before, a re-ask ran a fresh search, so the second answer could rest on different passages than the first (and
disagree with it). Now the last library answer's question, excerpts and text are kept for a while (per chat on
Telegram, per server for MCP), and a short re-write request reuses them with no new search. When nothing is kept
(or it expired), the request falls through to the normal path.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from .books import BookAnswer, Hit, grounded_answer, normalize_ar

REDO_MAX_AGE = 30 * 60          # seconds a library answer stays available for a re-write
REDO_MAX_CHARS = 160            # a re-write request is short; a long message is a new question

_VERB = r"(?:اعد|اعيد|عيد|عيدلي|اعدلي|اعادة|اعاده|رتب|رتبلي|صيغ|صغ|اكتب|اكتبلي)"
_OBJ = (r"(?:ال)?(?:جواب|اجابه|صياغه|كتابه|ترتيب|رد|شرح)|بالقالب|بقالب|(?:ب|ع|على)?نفس|"
        r"كمان مره|مره تانيه|مره ثانيه|بشكل|بطريقه|بصيغه|كقائمه|بنقاط|ب?اختصار|اقصر|اطول")
_REDO_AR = re.compile(rf"^\s*(?:(?:لو سمحت|بليز|طيب|ممكن)\s*[،,]?\s*)?{_VERB}\b.*?(?:{_OBJ})", re.S)
_REDO_AR_BARE = re.compile(rf"^\s*{_VERB}\s*[.!؟?]*\s*$")
_REDO_EN = re.compile(
    r"^\s*(?:please\s*,?\s*)?(?:re-?do|re-?phrase|re-?format|re-?write|re-?word|say (?:it|that) again|"
    r"answer again|again)\b|\b(?:in|with|using) the template\b", re.I)


def is_redo(text: str) -> bool:
    t = (text or "").strip()
    if not t or len(t) > REDO_MAX_CHARS:
        return False
    n = normalize_ar(t)
    return bool(_REDO_AR.search(n) or _REDO_AR_BARE.search(n) or _REDO_EN.search(t))


@dataclass
class LastAnswer:
    question: str
    hits: list[Hit]
    lang: str
    answer: str
    at: float = field(default_factory=time.monotonic)


class AnswerMemory:
    """The last library answer per key (a chat id; a constant for the MCP server). In memory only."""

    def __init__(self, max_age: float = REDO_MAX_AGE, clock=time.monotonic):
        self.max_age, self.clock = max_age, clock
        self._by: dict[object, LastAnswer] = {}

    def put(self, key, question: str, hits: list[Hit], lang: str, answer: str) -> None:
        if hits:
            self._by[key] = LastAnswer(question, list(hits), lang, answer, self.clock())
            while len(self._by) > 50:
                self._by.pop(next(iter(self._by)))

    def get(self, key) -> LastAnswer | None:
        last = self._by.get(key)
        if last is None or self.clock() - last.at > self.max_age:
            return None
        return last


def rephrase(model, last: LastAnswer, request: str, *, threshold: float = 0.55, cap: float = 0.95) -> BookAnswer:
    """Re-write `last` from its own excerpts, following `request`. No search."""
    q = (f"{last.question}\n\n"
         f"REWRITE REQUEST from the user: {request.strip()}\n"
         "Rewrite your previous answer to the question above as requested, using ONLY the same excerpts. "
         "Do not add facts that are not in the excerpts. Keep every item of the previous answer that the excerpts "
         f"support.\nPrevious answer:\n{last.answer[:1500]}")
    return grounded_answer(model, q, last.hits, threshold=threshold, cap=cap, lang=last.lang)
