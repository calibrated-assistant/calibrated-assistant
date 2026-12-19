"""What kind of answer a request wants: a list/recount (سرد), a fact (حقيقة), steps (خطوات) or an analysis (تحليل).

Keyword rules only (no model call), Arabic (Levantine and MSA) and English. Used to cap confidence on list and
summary answers and to pick the answer template. Order matters: steps, then list, then analysis; anything else is
a fact.
"""
from __future__ import annotations

import re

from .books import normalize_ar

LIST, FACT, STEPS, ANALYSIS = "list", "fact", "steps", "analysis"
KINDS = (LIST, FACT, STEPS, ANALYSIS)

# Words are matched on normalize_ar() text: no tashkeel, alef forms unified (أ/إ/آ -> ا), casefolded.
_STEPS = re.compile(
    r"خطوات|خطوه بخطوه|كيف (?:ب|ا|ن)?(?:عمل|سوي|نصب|ثبت|شغل|ركب|ضيف|جهز|حمل|فعل)|"
    r"طريقه (?:عمل|تثبيت|تشغيل|تركيب)|شو لازم اعمل|"
    r"\bhow (?:do|can|should) (?:i|we|you)\b|\bhow to\b|\bsteps?\b|\bstep[- ]by[- ]step\b|\binstall|\bset ?up\b"
)
_LIST = re.compile(
    r"\bسرد|\bاسرد|\bعدد(?:لي)?\b|\bعددي|\bلخص|تلخيص|ملخص|\bاذكر|\bقائمه|"
    r"(?:شو|ما|ايش|وش) (?:هي|هم)?\s*(?:ال)?(?:اسباب|انواع|نقاط|شروط|مراحل|عناصر|مكونات|حالات|فوائد|مزايا)|"
    r"\b(?:ال)?اسباب\b|"
    r"\blist\b|\benumerate\b|\bsummar|\bwhat are the\b|\breasons\b|\btypes of\b|\bkey points\b|\boverview\b"
)
_ANALYSIS = re.compile(
    r"\bحلل|تحليل|\bقارن|مقارنه|\bليش\b|\bلماذا\b|ايجابيات|سلبيات|\bرايك\b|\bقيم\b|تقييم|\bفرق بين\b|"
    r"\banaly|\bcompare\b|\bcomparison\b|\bwhy\b|\bpros and cons\b|\bevaluate\b|\bassess\b|\btrade-?offs?\b|"
    r"\bdifference between\b"
)


def request_kind(text: str) -> str:
    t = normalize_ar(text or "")
    if _STEPS.search(t):
        return STEPS
    if _LIST.search(t):
        return LIST
    if _ANALYSIS.search(t):
        return ANALYSIS
    return FACT
