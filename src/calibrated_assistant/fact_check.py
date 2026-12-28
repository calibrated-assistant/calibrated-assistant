"""Check a report's numbers line by line against sources (toolkit batch 1, Allan's request 28 Dec 2026).

Allan's rule: a source's claim is not a proven fact. Each number in a report gets one status:

* «مثبت»      found in an EVIDENCE source (a file Allan gave, or a page fetched this turn: kind file / url);
* «ادعاء»     found only in a CLAIM source (a preprint, a press release, someone's message, a model-written text,
               a memory note): it is what the source says, not a checked fact;
* «تعارض»     a source talks about the same thing (two or more shared keywords in one sentence) with a DIFFERENT
               number: the line shows both, and the report's confidence is capped at 70%;
* «بلا مصدر»  no source has it.

Deterministic, standard library only, no model call: the same report and sources always give the same table.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .language_tools import _norm_ar, numbers

EVIDENCE_KINDS = ("file", "url")
CLAIM_KINDS = ("preprint", "press", "message", "user_text", "model_written", "memory", "note", "claim")
CONFLICT_CAP = 0.70

PROVEN, CLAIM, CONFLICT, NONE = "proven", "claim", "conflict", "none"
LABEL_AR = {PROVEN: "مثبت", CLAIM: "ادعاء المصدر", CONFLICT: "تعارض", NONE: "بلا مصدر"}
LABEL_EN = {PROVEN: "proven", CLAIM: "source's claim", CONFLICT: "conflict", NONE: "no source"}

_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "was", "were", "are", "has", "have", "per", "about", "into",
    "في", "من", "على", "الى", "عن", "مع", "هذا", "هذه", "التي", "الذي", "كان", "كانت", "بعد", "قبل", "حتى", "عند",
    "كل", "او", "ثم", "انه", "انها", "هو", "هي", "ما", "لا", "بين", "عشان", "لحد", "يوم", "سنة",
}
_SENT = re.compile(r"(?<=[.!?؟\n])\s+|\n+")


def keywords(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[A-Za-z\u0600-\u06ff][A-Za-z\u0600-\u06ff\-]{2,}", _norm_ar(text)):
        w = re.sub(r"^(?:وال|بال|فال|كال|لل|ال)(?=[\u0600-\u06ff]{3,})", "", w)   # strip Arabic article/prefixes
        if w not in _STOP and len(w) >= 3:
            out.add(w)
    return out


@dataclass
class Source:
    title: str
    kind: str                      # file | url | preprint | press | message | user_text | model_written | memory | note
    text: str
    date: str = ""
    url: str = ""

    @property
    def is_evidence(self) -> bool:
        return self.kind in EVIDENCE_KINDS

    def ref(self) -> str:
        return self.title + (f" ({self.date})" if self.date else "")


@dataclass
class NumberCheck:
    value: str
    status: str
    sources: list[str] = field(default_factory=list)      # where it was found
    other: list[str] = field(default_factory=list)        # conflict: «source: number»


@dataclass
class LineCheck:
    line_no: int
    line: str
    numbers: list[NumberCheck] = field(default_factory=list)


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT.split(text or "") if s.strip()]


def check_report(report: str, sources: list[Source]) -> list[LineCheck]:
    sent_index = [(src, s, keywords(s), numbers(s)) for src in sources for s in _sentences(src.text)]
    out: list[LineCheck] = []
    for i, line in enumerate((report or "").splitlines(), 1):
        nums = numbers(line)
        if not nums:
            continue
        kw = keywords(line)
        lc = LineCheck(i, line.strip())
        for n in dict.fromkeys(nums):
            ev = [src.ref() for src, s, k, ns in sent_index if n in ns and src.is_evidence and len(kw & k) >= 1]
            cl = [src.ref() for src, s, k, ns in sent_index if n in ns and not src.is_evidence and len(kw & k) >= 1]
            related = [(src, ns) for src, s, k, ns in sent_index if len(kw & k) >= 2 and n not in ns and ns]
            if ev:
                lc.numbers.append(NumberCheck(n, PROVEN, list(dict.fromkeys(ev))))
            elif cl:
                lc.numbers.append(NumberCheck(n, CLAIM, list(dict.fromkeys(cl))))
            elif related:
                other = list(dict.fromkeys(f"{src.ref()}: {', '.join(ns[:3])}" for src, ns in related))[:3]
                lc.numbers.append(NumberCheck(n, CONFLICT, [], other))
            else:
                lc.numbers.append(NumberCheck(n, NONE))
        out.append(lc)
    return out


def summary(results: list[LineCheck]) -> dict:
    counts = {PROVEN: 0, CLAIM: 0, CONFLICT: 0, NONE: 0}
    for lc in results:
        for nc in lc.numbers:
            counts[nc.status] += 1
    total = sum(counts.values())
    if total == 0:
        conf = None
    else:
        conf = round(0.05 + 0.90 * counts[PROVEN] / total, 2)
        if counts[CONFLICT] or counts[CLAIM]:
            conf = min(conf, CONFLICT_CAP)
    return {"counts": counts, "total": total, "confidence": conf}


def render(results: list[LineCheck], lang: str = "ar") -> str:
    lab = LABEL_AR if lang == "ar" else LABEL_EN
    s = summary(results)
    if not s["total"]:
        return "ما لقيت أرقام بالتقرير أفحصها." if lang == "ar" else "No numbers found in the report."
    c = s["counts"]
    head = (f"فحصت {s['total']} رقم بندًا بندًا: {c[PROVEN]} مثبت، {c[CLAIM]} ادعاء مصدر، {c[CONFLICT]} تعارض، "
            f"{c[NONE]} بلا مصدر." if lang == "ar" else
            f"Checked {s['total']} numbers line by line: {c[PROVEN]} proven, {c[CLAIM]} source claims, "
            f"{c[CONFLICT]} conflicts, {c[NONE]} without a source.")
    lines = [head, ""]
    for lc in results:
        lines.append(f"{'س' if lang == 'ar' else 'L'}{lc.line_no}: {lc.line[:160]}")
        for nc in lc.numbers:
            where = ""
            if nc.sources:
                where = (" — من: " if lang == "ar" else " — from: ") + "، ".join(nc.sources[:2])
            if nc.other:
                where = (" — المصدر بيقول: " if lang == "ar" else " — the source says: ") + " | ".join(nc.other)
            lines.append(f"  • {nc.value}: {lab[nc.status]}{where}")
    if c[CONFLICT] or c[CLAIM]:
        lines += ["", "فيه تعارض أو ادعاءات مش مفحوصة، فالثقة بالتقرير ما بتطلع فوق 70٪." if lang == "ar" else
                  "There are conflicts or unchecked claims, so confidence in the report is capped at 70%."]
    if s["confidence"] is not None:
        pct = int(round(s["confidence"] * 100))
        lines += ["", f"⚖️ ثقة {pct}٪" if lang == "ar" else f"⚖️ Confidence {pct}%"]
    return "\n".join(lines)


def label_finding(kind: str, lang: str = "ar") -> str:
    """How a research finding is introduced: a fact only from evidence, otherwise «حسب المصدر»."""
    if kind in EVIDENCE_KINDS:
        return "ثابت من المصدر" if lang == "ar" else "verified in the source"
    return "حسب ادعاء المصدر (مش مفحوص)" if lang == "ar" else "according to the source (unverified)"
