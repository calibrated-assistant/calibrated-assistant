"""Title-aware ranking: a passage from a LESSON whose title the question names outranks a book passage.

Lessons are short sources Allan wrote for one topic; their title starts with «Lesson:» (or «درس:»). When the
question names that title («شو أسباب VOID بدرس كود موقع ميزان (2)؟»), the lesson IS the answer, so its passages get
a larger boost than a book whose title happens to share words with the question. Plain Python, no model call.
"""
from __future__ import annotations

import re

from .books import tokens

LESSON_PREFIX = re.compile(r"^\s*(?:lesson|درس)\s*[:：\-–]\s*", re.I)
LESSON_TITLE_BOOST = 4.0     # full title match on a lesson
BOOK_TITLE_BOOST = 1.5       # full title match on a book, paper or note source
LESSON_BASE_BOOST = 0.5      # any lesson passage that the search found at all, title named or not
MIN_TITLE_OVERLAP = 0.5      # at least half the title's words must be in the question

_STOP = {
    # English
    "a", "an", "the", "of", "in", "on", "for", "to", "and", "or", "is", "are", "what", "how", "why", "with",
    "from", "by", "about", "part", "lesson", "book", "chapter",
    # Arabic (already normalised by books.normalize_ar: alef forms unified, no tashkeel)
    "في", "من", "عن", "على", "الى", "او", "و", "شو", "كيف", "ليش", "هو", "هي", "هاد", "هاي", "درس", "بدرس",
    "الدرس", "كتاب", "ال", "مع", "اللي", "ما",
}
_AR_PREFIXES = ("بال", "وال", "لل", "ال", "ب", "و", "ل")


def is_lesson(title: str) -> bool:
    return bool(LESSON_PREFIX.match(title or ""))


def _stem(tok: str) -> str:
    if len(tok) > 3 and "\u0600" <= tok[0] <= "\u06ff":
        for p in _AR_PREFIXES:
            if tok.startswith(p) and len(tok) - len(p) >= 2:
                return tok[len(p):]
    return tok


def _words(text: str) -> set[str]:
    return {_stem(t) for t in tokens(text) if t not in _STOP and _stem(t) not in _STOP}


def title_overlap(title: str, queries) -> float:
    """Share of the title's meaningful words (prefix removed) that appear in any of the queries, 0..1."""
    words = _words(LESSON_PREFIX.sub("", title or ""))
    if not words:
        return 0.0
    q: set[str] = set()
    for s in queries or ():
        q |= _words(s)
    return len(words & q) / len(words)


def title_boost(title: str, queries) -> float:
    """Extra score for a passage from a source titled `title`, given the search queries."""
    lesson = is_lesson(title)
    ov = title_overlap(title, queries)
    boost = LESSON_BASE_BOOST if lesson else 0.0
    if ov >= MIN_TITLE_OVERLAP:
        boost += (LESSON_TITLE_BOOST if lesson else BOOK_TITLE_BOOST) * ov
    return round(boost, 4)
