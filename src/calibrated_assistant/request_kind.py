"""What shape of answer a request asks for: a short fact, a structured summary, steps, or an analysis.

19 Dec 2026: Allan asked «راجع معلوماتك واعمل سرد مرتب» and got four crammed lines mixing three papers,
because every library answer was squeezed into «at most 4 short lines, no lists». A request for a review,
a list or a summary now gets sections and bullets; small talk and quick facts stay short.
"""
from __future__ import annotations

import re

from .friend import norm

# Arabic (MSA and Levantine) and English cues, matched on norm()-ed text (ة→ه, أ→ا, no punctuation)
_SUMMARY = re.compile(
    r"(سرد|مرتب|رتب|رتبلي|نظم|لخص|لخصلي|تلخيص|ملخص|راجع|مراجعه|استعرض|عددلي|اذكر|اذكرلي|قائمه|"
    r"بنقاط|شكل نقاط|بالقالب|قالب|اقسام|قسم لكل|كل مصدر|جدول|قارن|مقارنه|الفرق بين|"
    r"\bsummar|\breview\b|\blist\b|\boutline|\boverview|\bcompare|\bbullet|\btemplate|\bsections?\b)",
    re.I)
_STEPS = re.compile(r"(خطوات|خطوه خطوه|كيف بعمل|كيف اعمل|طريقه|steps|step by step|how do i|how to)", re.I)
_ANALYSIS = re.compile(r"(حلل|تحليل|قيم|تقييم|رايك|شو رايك|ايجابيات|سلبيات|مخاطر|analy[sz]|evaluate|pros and cons|assess)",
                       re.I)

SUMMARY, STEPS, ANALYSIS, FACT = "summary", "steps", "analysis", "fact"


def classify(text: str) -> str:
    t = norm(text)
    if _SUMMARY.search(t):
        return SUMMARY
    if _STEPS.search(t):
        return STEPS
    if _ANALYSIS.search(t):
        return ANALYSIS
    return FACT


def is_structured(text: str) -> bool:
    """True when the answer should keep headings and bullets instead of being cut to a few chat lines."""
    return classify(text) != FACT


# Appended to the chat system prompt; each one OVERRIDES the default «2 to 5 short lines, no lists».
_COMMON = (" Answer ONLY what was asked; keep different topics in different sections; never repeat a line; if a "
           "named item is missing from what you know, say so plainly instead of filling it in; say «not mentioned in "
           "X» rather than «does not exist».")
FORMAT_RULES = {
    SUMMARY: (" FORMAT OVERRIDE (the owner asked for a review, list or summary): ignore the 2-5 lines / no lists "
              "rule. Use one section per source or topic, each starting with a line «## <title>», then at most 3 "
              "bullets «- ...», one idea per bullet, in a logical order. End with «## الخلاصة»: at most 2 lines."),
    STEPS: (" FORMAT OVERRIDE (the owner asked how to do something): ignore the 2-5 lines / no lists rule. Give a "
            "numbered list «1. ...», one action per line, no introduction, at most 10 steps."),
    ANALYSIS: (" FORMAT OVERRIDE (the owner asked for an analysis or opinion): ignore the 2-5 lines / no lists rule. "
               "First line «الحكم: ...» (the verdict in one line), then «الأسباب:» with up to 4 bullets, then "
               "«المخاطر:» with up to 3 bullets."),
    FACT: "",
}


def format_rule(text: str) -> str:
    """The extra system instruction for the answer shape this request asks for ('' for a plain question)."""
    kind = classify(text)
    return FORMAT_RULES[kind] + (_COMMON if kind != FACT else "")


def last_user_text(history: list[dict]) -> str:
    for m in reversed(history or []):
        if m.get("role") == "user":
            c = m.get("content")
            return c if isinstance(c, str) else ""
    return ""
