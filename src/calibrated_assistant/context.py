"""Clean context per question (12 Dec 2026 test).

Each new question is answered on its own: the chat model sees ONLY the current message, so verdicts, numbers or
topics from the previous question cannot leak into this answer. The conversation is still stored and shown; it is
passed to the model only when the message is clearly a follow-up of the previous answer («اشرح أكتر», «ليش؟»,
«طيب والتاني؟», "why?", "more", a reference to «جوابك» / «اللي قلته» …). Claims were already judged from the
statement alone, and the «أكتر» button keeps its own explicit question + answer pair.
"""
from __future__ import annotations

import re

FOLLOWUP_TURNS = 6          # messages kept for a follow-up (3 exchanges)

_START = re.compile(
    r"^\s*(?:و\s*)?(?:كمان|كمّل|كمل|أكتر|اكتر|أكثر|اكثر|وضّح|وضح|وضحلي|وضّحلي|اشرح(?:لي)?\s+(?:أكتر|اكتر|أكثر|اكثر)|"
    r"يعني|طيب|ليش|ليه|لماذا|كيف يعني|شو قصدك|شو يعني|مثلاً|مثلا|مثال|عطيني مثال|والتاني|والثاني|والتالت|والثالث|"
    r"الأول|التاني|الثاني|البند|النقطة|نفس|هاد|هذا|هاي|هذه|هيك|بس|لا بقصد|قصدي)(?=[\s،,؟?!.:]|$)"
    r"|^\s*(?:continue|go on|more|why|elaborate|explain (?:that|it|more)|what about|and (?:what|how|why)|"
    r"for example|example|that one)\b",
    re.I)
_REF = re.compile(
    r"اللي قلته|اللي حكيته|اللي كتبته|اللي فوق|قبل شوي|جوابك|ردّك|ردك|كلامك|بالجواب|الجواب السابق|السؤال السابق|"
    r"\b(?:your (?:last|previous) (?:answer|reply)|you (?:just )?said|the previous (?:answer|question)|above)\b",
    re.I)


def is_followup(text: str) -> bool:
    t = (text or "").strip()
    return bool(t) and bool(_START.search(t) or _REF.search(t))


def context_for(history, text: str, keep: int = FOLLOWUP_TURNS) -> list[dict]:
    """The messages the chat model may see for this turn. `history` ends with the current user message."""
    msgs = list(history or [])
    current = msgs[-1] if msgs and msgs[-1].get("role") == "user" else {"role": "user", "content": text}
    if is_followup(text) and len(msgs) > 1:
        return msgs[-keep:]
    return [current]
