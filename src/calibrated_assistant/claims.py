"""A list of claims is judged ITEM BY ITEM (12 Dec 2026 test).

«جاوب على كل بند بنعم أو لا أو ما بعرف، مع نسبة ثقة» followed by 1) … 2) … 3) … used to go to the chat model as one
blob (it wrote one table with invented confidences) or to the judge as one "claim" («ما عندي فكرة عن القوائم»).
Now the list is split, every item goes through the calibration brain on its own (its own evidence caps, critique,
threshold), and the reply has one verdict + confidence number per item.
"""
from __future__ import annotations

import re

MAX_ITEMS = 10

_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
_LINE_ITEM = re.compile(r"^\s*(?:\(?([0-9٠-٩]{1,2})\s*[)\.\-–:]|[-•*▪])\s+(.+?)\s*$")
_INLINE_NUM = re.compile(r"(?:^|(?<=\s))\(?([0-9٠-٩]{1,2})\)\s*")
_VERDICT_ASK = re.compile(
    r"نعم\s*(?:أو|او|ولا|/)\s*لا|صح\s*(?:أو|او|ولا|/)\s*(?:غلط|خطأ)|ما بعرف|ادعاء|ادعاءات|بند|بنود|احكم|حكم على|"
    r"\byes\s*(?:or|/)\s*no\b|\btrue\s*(?:or|/)\s*false\b|\bclaims?\b|\bstatements?\b|\bi don'?t know\b",
    re.I)


def _clean(item: str) -> str:
    return re.sub(r"\s+", " ", item).strip(" \t-–:،,;؛")


def split_items(text: str) -> tuple[str, list[str]]:
    """(preamble, items). Items come from numbered/bulleted lines, or from inline «1) … 2) … 3) …» in sequence."""
    text = text or ""
    lines = text.splitlines()
    items, pre, started = [], [], False
    for ln in lines:
        m = _LINE_ITEM.match(ln)
        if m:
            started = True
            items.append(_clean(m.group(2)))
        elif started and items and ln.strip():
            items[-1] = _clean(items[-1] + " " + ln)        # a wrapped item continues on the next line
        elif not started:
            pre.append(ln)
    if len(items) >= 2:
        return "\n".join(pre).strip(), [i for i in items if i]
    # inline numbering: keep only markers that count 1, 2, 3 … in order
    marks, want = [], 1
    for m in _INLINE_NUM.finditer(text):
        if int(m.group(1).translate(_AR_DIGITS)) == want:
            marks.append(m)
            want += 1
    if len(marks) < 2:
        return text.strip(), []
    out = []
    for a, b in zip(marks, marks[1:] + [None]):
        out.append(_clean(text[a.end(): b.start() if b else len(text)]))
    return text[: marks[0].start()].strip(), [i for i in out if i]


def claim_list(text: str) -> list[str] | None:
    """The claims to judge one by one, or None when this is not a request for verdicts on a list."""
    pre, items = split_items(text)
    if len(items) < 2:
        return None
    if not _VERDICT_ASK.search(pre or text):
        return None
    return items[:MAX_ITEMS]


def _pct(c) -> int:
    try:
        v = float(c)
    except (TypeError, ValueError):
        v = 0.5
    return int(round(min(0.95, max(0.05, v if v == v else 0.5)) * 100))


def verdict(final: dict, lang: str = "ar") -> str:
    ans = (final.get("answer") or "idk").lower()
    if final.get("status") == "error_after_retries" or final.get("error"):
        return "ما قدرت أحكم هلأ (الموديل مشغول)" if lang == "ar" else "could not judge now (model busy)"
    if ans in ("yes", "no"):
        word = {"yes": "صح", "no": "غلط"}[ans] if lang == "ar" else {"yes": "Yes", "no": "No"}[ans]
        return f"{word} · ثقة {_pct(final.get('confidence'))}٪" if lang == "ar" else \
            f"{word} · {_pct(final.get('confidence'))}% confidence"
    return "ما بعرف · ثقة 50٪" if lang == "ar" else "I don't know · 50% confidence"


def format_results(results: list[tuple[str, dict]], lang: str = "ar", *, total: int | None = None) -> str:
    """One numbered line per claim: the claim, then its own verdict and confidence (and source when it is not memory)."""
    n = len(results)
    head = (f"حكمت على كل بند لحاله ({n} بنود):" if lang == "ar" else f"Each claim judged on its own ({n}):")
    out = [head]
    for i, (claim, thought) in enumerate(results, 1):
        final = (thought or {}).get("final") or {}
        src = (thought or {}).get("first_source")
        src_txt = f" · المصدر: {src}" if lang == "ar" and src in ("tool", "data") else \
            (f" · source: {src}" if src in ("tool", "data") else "")
        short = claim if len(claim) <= 140 else claim[:137].rsplit(" ", 1)[0] + " …"
        out.append(f"{i}) {short}\n   ← {verdict(final, lang)}{src_txt}")
    if total and total > n:
        out.append(f"(أول {n} بنود بس من {total})" if lang == "ar" else f"(first {n} of {total} only)")
    return "\n".join(out)
