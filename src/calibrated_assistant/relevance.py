"""Minimum relevance: passages that are far weaker than the best match, or about another subject, never reach the answer.

The 19 Dec check found passages at 0.45 of the top score, from unrelated subjects, inside answers. Two rules, applied
to the hits just before they are given to the model:

1. Relative score. Each hit is compared with the best hit OF ITS OWN KIND (library passages with library passages,
   remembered facts with facts, because their scores are on different scales). Below MIN_RELEVANCE (0.50) it is dropped.
2. Topic. A hit written in the same script as the question must share at least one meaningful word with the question
   (or with its source title). A hit in another language (an English lesson for an Arabic question) cannot be checked
   word by word, so for it rule 1 alone decides.

The best hit always passes rule 1; if it fails rule 2 too, nothing is left and the caller says «ما بعرف».
"""
from __future__ import annotations

from .books import Hit, tokens

MIN_RELEVANCE = 0.50

_STOP = {
    "a", "an", "the", "of", "in", "on", "for", "to", "and", "or", "is", "are", "was", "what", "how", "why", "with",
    "from", "by", "about", "it", "this", "that", "do", "does", "can", "be", "i", "you", "me", "my", "tell",
    "في", "من", "عن", "على", "الى", "او", "و", "شو", "كيف", "ليش", "هو", "هي", "هاد", "هاي", "مع", "اللي", "ما",
    "بدي", "احكيلي", "قلي", "اشرح", "اشرحلي", "ممكن", "انا", "انت", "كان", "بس", "يعني", "لي", "الي", "ايش", "وش",
}
_AR_PREFIXES = ("بال", "وال", "لل", "ال", "ب", "و", "ل")


def _stem(tok: str) -> str:
    if len(tok) > 3 and "\u0600" <= tok[0] <= "\u06ff":
        for p in _AR_PREFIXES:
            if tok.startswith(p) and len(tok) - len(p) >= 2:
                return tok[len(p):]
    return tok


def content_words(text: str) -> set[str]:
    out = set()
    for t in tokens(text):
        s = _stem(t)
        if t in _STOP or s in _STOP or (len(s) < 3 and not s.isdigit()):
            continue
        out.add(s)
    return out


def _script(text: str) -> str:
    ar = sum(1 for c in text or "" if "\u0600" <= c <= "\u06ff")
    la = sum(1 for c in text or "" if c.isascii() and c.isalpha())
    return "ar" if ar > la else "la"


def _kind(h: Hit) -> str:
    return "note" if str(h.book_id).startswith("note:") else "lib"


def on_topic(question: str, hit: Hit) -> bool:
    if _script(question) != _script(hit.text):
        return True                    # cross-lingual: cannot judge by shared words; the score rule decides
    q = content_words(question)
    if not q:
        return True
    return bool(q & (content_words(hit.text) | content_words(hit.title)))


def relevant_hits(question: str, hits: list[Hit], *, min_relevance: float = MIN_RELEVANCE) -> list[Hit]:
    """The hits worth showing the model, in their original order."""
    if not hits:
        return []
    top: dict[str, float] = {}
    for h in hits:
        top[_kind(h)] = max(top.get(_kind(h), 0.0), float(h.score or 0.0))
    out = []
    for h in hits:
        best = top.get(_kind(h), 0.0)
        rel = (float(h.score or 0.0) / best) if best > 0 else 1.0
        if rel < min_relevance:
            continue
        if not on_topic(question, h):
            continue
        out.append(h)
    return out
