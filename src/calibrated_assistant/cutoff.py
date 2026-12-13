"""The model's knowledge cutoff: never a flat «no» about something that may simply be newer than the model.

A model that has never heard of a standard, paper, model, product, law or event tends to answer «no, that does
not exist». After its training cutoff that is a claim without evidence (12 Dec 2026 test: ERC-8004, a real 2025
Ethereum standard, was judged «غلط» at 0.80). The honest answers are «ما بعرف» or a check with a tool.

Two layers:
  1. the prompts say it (judge, critique, chat);
  2. this post-check: a «no» from the model's own memory is turned into IDK when the statement points after the
     cutoff (a year >= the cutoff year, an arXiv id newer than the cutoff) or the model's own reason is "I have
     not heard of it" ("no known", "does not exist", «ما في … معروف»).
The cutoff is OTHMAN_KNOWLEDGE_CUTOFF (YYYY-MM), default 2024-06 (the default open-weight model's cutoff).
"""
from __future__ import annotations

import os
import re

DEFAULT_CUTOFF = "2024-06"

PROMPT_RULE = (
    "KNOWLEDGE CUTOFF: your training data stops at a cutoff and today's date may be much later. Never answer no, "
    "«لا» or «غلط», and never say something does not exist, only because you have not heard of it (a standard, "
    "paper, arXiv id, model, product, version, law, company or event): it may be newer than your training. "
    "In that case the answer is idk / «ما بعرف», or check it with a tool when one is available."
)

_YEAR = re.compile(r"(?<!\d)(20\d\d)(?!\d)")
_ARXIV = re.compile(r"(?<![\d.])(\d{2})(0[1-9]|1[0-2])\.\d{4,5}(?:v\d+)?(?![\d])")
_UNFAMILIAR = re.compile(
    r"not aware|no known|not known|unknown|never heard|no such|does not exist|doesn't exist|do not exist|"
    r"don't exist|not exist|no record|not recogni[sz]|unfamiliar|not familiar|no information|cannot find|"
    r"can't find|could not find|no reference|after my (?:knowledge|training)|knowledge cutoff|training data|"
    r"future|not a real|"
    r"ما في\s.{0,40}معروف|مافي\s.{0,40}معروف|مش معروف|غير معروف|ما سمعت|مش موجود|غير موجود|ما في معلومات|"
    r"لا يوجد\s.{0,30}معروف|بعد تاريخ معرفتي|مستقبل",
    re.I | re.S)
_DENIAL = re.compile(
    r"(?:ما في|مافي|لا يوجد|ما بوجد)\s+(?:أي\s+)?(?:معيار|ورقة|بحث|منتج|نموذج|موديل|إصدار|اصدار|بروتوكول|"
    r"اقتراح|قانون|شركة|مشروع)\S*\s.{0,60}?(?:معروف|بهالاسم|بهذا الاسم|بهاد الاسم)|"
    r"(?:مش|غير)\s+موجود|"
    r"\b(?:does not|doesn't) exist\b|\bthere is no (?:such|known)\b|\bno (?:such|known) "
    r"(?:standard|paper|model|product|protocol|proposal|erc|eip|version|law|company)\b|\bis not a real\b",
    re.I | re.S)


def cutoff(env: dict | None = None) -> tuple[int, int]:
    raw = (env if env is not None else os.environ).get("OTHMAN_KNOWLEDGE_CUTOFF") or DEFAULT_CUTOFF
    m = re.fullmatch(r"\s*(\d{4})-(\d{1,2})\s*", raw)
    if not m or not 1 <= int(m.group(2)) <= 12:
        m = re.fullmatch(r"(\d{4})-(\d{1,2})", DEFAULT_CUTOFF)
    return int(m.group(1)), int(m.group(2))


def after_cutoff_markers(text: str, env: dict | None = None) -> list[str]:
    """Signs in the text that it is about something at or after the cutoff."""
    cy, cm = cutoff(env)
    out = []
    for y in {int(x) for x in _YEAR.findall(text or "")}:
        if y >= cy:
            out.append(f"year {y} >= cutoff {cy}")
    for yy, mm in _ARXIV.findall(text or ""):
        if (2000 + int(yy), int(mm)) > (cy, cm):
            out.append(f"arXiv {yy}{mm} is newer than the cutoff {cy}-{cm:02d}")
    return sorted(out)


def unfamiliar(rationale: str) -> bool:
    """The model's reason boils down to "I have not heard of it"."""
    return bool(_UNFAMILIAR.search(rationale or ""))


def guard(statement: str, answer: str, rationale: str = "", env: dict | None = None) -> str:
    """Why a «no» must become IDK, or "" when the «no» may stand."""
    if (answer or "").lower() != "no":
        return ""
    marks = after_cutoff_markers(statement, env)
    if marks:
        return "; ".join(marks)
    if unfamiliar(rationale):
        return "the only reason given is that the model does not know it"
    return ""


def chat_postcheck(reply: str, lang: str = "ar") -> str:
    """A chat reply that flatly denies something exists gets one honest line: it may be newer than the model."""
    if not reply or not _DENIAL.search(reply):
        return reply
    note = ("⚠️ ما بعرف أكيد: ممكن يكون هاد أحدث من معلوماتي، فما بقدر أقول «لا». بدها تحقق بالأدوات (بحث ويب)."
            if lang == "ar" else
            "⚠️ I don't know for sure: this may be newer than my training data, so I can't say «no». "
            "It needs a check with a tool (web search).")
    return reply.rstrip() + "\n" + note
