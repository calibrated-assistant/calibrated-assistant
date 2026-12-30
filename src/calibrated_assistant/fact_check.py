"""Check a report's numbers line by line against sources (toolkit batch 1, Allan's request 28 Dec 2026).

Allan's rule: a source's claim is not a proven fact. Each number in a report gets one status:

* «مثبت»      found in an EVIDENCE source (a file Allan gave, or a page fetched this turn: kind file / url);
* «ادعاء»     found only in a CLAIM source (a preprint, a press release, someone's message, a model-written text,
               a memory note): it is what the source says, not a checked fact;
* «تعارض»     a source talks about the same thing (two or more shared keywords in one sentence) with a DIFFERENT
               number measuring the SAME kind of quantity: the line shows both, and the report's confidence is capped
               at 70%;
* «بلا مصدر»  no source has it (or the source only mentions an unrelated kind of number).

Deterministic, standard library only, no model call: the same report and sources always give the same table.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .language_tools import _AR_DIGITS, _norm_ar, numbers

EVIDENCE_KINDS = ("file", "url")
CLAIM_KINDS = ("preprint", "press", "message", "user_text", "model_written", "memory", "note", "claim")
CONFLICT_CAP = 0.70

PROVEN, CLAIM, CONFLICT, NONE = "proven", "claim", "conflict", "none"
LABEL_AR = {PROVEN: "مثبت", CLAIM: "ادعاء المصدر", CONFLICT: "تعارض", NONE: "بلا مصدر"}
LABEL_EN = {PROVEN: "proven", CLAIM: "source's claim", CONFLICT: "conflict", NONE: "no source"}

_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "was", "were", "are", "has", "have", "per", "about", "into",
    "في", "من", "على", "الى", "عن", "مع", "هذا", "هذه", "التي", "الذي", "كان", "كانت", "بعد", "قبل", "حتى", "عند",
    "كل", "او", "ثم", "انه", "انها", "هو", "هي", "ما", "لا", "بين", "عشان", "لحد", "يوم", "سنة", "حوالي", "تقريبا",
    "نسمة", "عدد", "شركة",
}
_SENT = re.compile(r"(?<=[.!?؟؛;\n])(?<!\bInc\.)(?<!\bLtd\.)(?<!\bCorp\.)(?<!\bMr\.)(?<!\bDr\.)(?<!\bSt\.)\s+|\n+")
_CLAUSE_CONJ = re.compile(r"[،,]\s*(?=و[\u0600-\u06ff]|and\b|but\b|while\b|whereas\b)", re.I)

_SCALE_MAP: dict[str, tuple[float, str]] = {
    "الف": (1e3, "ألف"), "الاف": (1e3, "آلاف"), "الوف": (1e3, "ألوف"),
    "مليون": (1e6, "مليون"), "ملايين": (1e6, "ملايين"),
    "مليار": (1e9, "مليار"), "مليارات": (1e9, "مليارات"), "بليون": (1e9, "بليون"),
    "تريليون": (1e12, "تريليون"),
    "thousand": (1e3, "thousand"), "k": (1e3, "k"),
    "million": (1e6, "million"), "mn": (1e6, "million"),
    "billion": (1e9, "billion"), "bn": (1e9, "billion"),
    "trillion": (1e12, "trillion"),
}

_QTY_RE = re.compile(
    r"(?P<pre_curr>[\$€£₪])?\s*"
    r"(?P<num>\d+(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)\s*"
    r"(?P<unit>%|٪|بالمئة|بالمية|percent|ألف|الف|آلاف|الاف|ألوف|الوف|مليون|ملايين|مليار|مليارات|بليون|تريليون|"
    r"thousand|million|billion|trillion|mn\b|bn\b|"
    r"دولار|شيكل|يورو|ريال|دينار|USD\b|EUR\b|ILS\b|SAR\b|JOD\b)?",
    re.I,
)

_YEAR_CUE_RE = re.compile(
    r"(?:سنة|عام|تأسست|تاسست|تأسيس|تاسيس|ولدت?|منذ|في\s+عام|in\b|year\b|founded|established|born|since)",
    re.I,
)
_FOUNDING_CUE_RE = re.compile(r"(?:تأسست|تاسست|تأسيس|تاسيس|انشئت|أنشئت|founded|established)", re.I)
_POP_CUE_RE = re.compile(r"(?:سكان|نسمة|مواطن|مقيم|population|residents|inhabitants|citizens)", re.I)
_APPROX_CUE_RE = re.compile(r"(?:حوالي|تقريبا|تقريباً|نحو|قرابة|about|around|approximately|roughly|nearly|~)", re.I)
_CURR_UNITS = {"$", "€", "£", "₪", "دولار", "شيكل", "يورو", "ريال", "دينار", "usd", "eur", "ils", "sar", "jod"}
_PCT_UNITS = {"%", "٪", "بالمئة", "بالمية", "percent"}


def keywords(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[A-Za-z\u0600-\u06ff][A-Za-z\u0600-\u06ff\-]{2,}", _norm_ar(text)):
        w = re.sub(r"^(?:وال|بال|فال|كال|لل|ال)(?=[\u0600-\u06ff]{3,})", "", w)   # strip Arabic article/prefixes
        if w not in _STOP and len(w) >= 3:
            out.add(w)
    return out


def split_clauses(line: str) -> list[str]:
    """Split a line into independent claim clauses (on sentence punctuation or conjunction commas)."""
    text = (line or "").strip()
    if not text:
        return []
    parts: list[str] = []
    for sent in _SENT.split(text):
        sent = sent.strip()
        if not sent:
            continue
        sub = [p.strip() for p in _CLAUSE_CONJ.split(sent) if p.strip()]
        if len(sub) > 1:
            parts.extend(sub)
        else:
            comma_parts = [p.strip() for p in re.split(r"[،,]\s+", sent) if p.strip()]
            if len(comma_parts) > 1 and sum(1 for p in comma_parts if re.search(r"\d", p) and len(keywords(p)) >= 2) >= 2:
                parts.extend(comma_parts)
            else:
                parts.append(sent)
    return parts or [text]


@dataclass
class Quantity:
    display: str          # e.g. "5 مليون", "1976", "46%"
    raw_num: str          # e.g. "5", "1976", "46"
    value: float          # scaled numeric value, e.g. 5000000.0
    scale: float          # 1, 1e3, 1e6, 1e9, 1e12
    kind: str             # percent | currency | year | population | scaled | number
    approx: bool = False
    founding: bool = False


def extract_quantities(text: str) -> list[Quantity]:
    """Extract numbers together with their scale words (ألف/مليون/مليار/million/...) and semantic quantity kind."""
    norm = (text or "").translate(_AR_DIGITS)
    out: list[Quantity] = []
    for m in _QTY_RE.finditer(norm):
        raw = m.group("num")
        try:
            base = float(raw.replace(",", ""))
        except ValueError:
            continue
        pre_curr = (m.group("pre_curr") or "").strip()
        unit = (m.group("unit") or "").strip()
        unit_norm = _norm_ar(unit) if unit else ""

        scale = 1.0
        kind = "number"
        display = raw.replace(",", "") if "," not in raw else raw

        if pre_curr or unit_norm in _CURR_UNITS:
            kind = "currency"
            display = f"{pre_curr}{raw}" + (f" {unit}" if unit else "")
        elif unit_norm in _PCT_UNITS:
            kind = "percent"
            display = f"{raw}%"
        elif unit_norm in _SCALE_MAP:
            scale, _ = _SCALE_MAP[unit_norm]
            kind = "scaled"
            display = f"{raw} {unit}"

        val = base * scale
        ctx_before = norm[max(0, m.start() - 30):m.start()]
        ctx_around = norm[max(0, m.start() - 45):min(len(norm), m.end() + 45)]
        approx = bool(_APPROX_CUE_RE.search(ctx_before))
        founding = bool(_FOUNDING_CUE_RE.search(ctx_around))

        if kind in ("scaled", "number") and _POP_CUE_RE.search(ctx_around):
            if scale == 1.0 and base == int(base) and 1900 <= int(base) <= 2100 and (
                _YEAR_CUE_RE.search(ctx_before) or re.search(r"(?:عام|سنة|في|in|as of)\s*$", ctx_before, re.I)
            ):
                kind = "year"
            elif scale >= 1e3 or base >= 10_000:
                kind = "population"
        elif kind == "number" and scale == 1.0 and base == int(base) and 1000 <= int(base) <= 2100:
            if _YEAR_CUE_RE.search(ctx_around) or (1800 <= int(base) <= 2099 and "," not in raw):
                kind = "year"

        out.append(Quantity(display=display.strip(), raw_num=raw.replace(",", ""), value=val, scale=scale,
                            kind=kind, approx=approx, founding=founding))
    return out


def quantities_match(q1: Quantity, q2: Quantity) -> bool:
    """True when two quantities represent the same measurement and value (allowing ~15% tolerance on approximate scaled values)."""
    if q1.kind == "percent" or q2.kind == "percent":
        if q1.kind != q2.kind:
            return False
        return abs(q1.value - q2.value) <= 1e-6
    if q1.kind == "currency" or q2.kind == "currency":
        if q1.kind != q2.kind:
            return False
        return abs(q1.value - q2.value) <= 1e-6
    if q1.kind == "year" or q2.kind == "year":
        return abs(q1.value - q2.value) <= 1e-6
    if abs(q1.value - q2.value) <= 1e-6:
        return True
    if (q1.approx or q2.approx or q1.scale >= 1e6 or q2.scale >= 1e6) and q1.value >= 1000 and q2.value >= 1000:
        hi = max(q1.value, q2.value)
        if abs(q1.value - q2.value) / hi <= 0.15:
            return True
    return False


def quantities_compatible_for_conflict(claim_q: Quantity, src_q: Quantity) -> bool:
    """True only when src_q measures the same kind of quantity as claim_q (never flag 2026 or 15.5 against 1976 / 5M)."""
    if claim_q.kind == "percent":
        return src_q.kind == "percent"
    if claim_q.kind == "currency":
        return src_q.kind == "currency"
    if claim_q.kind == "year":
        if src_q.kind != "year":
            return False
        if claim_q.founding and not src_q.founding:
            return False
        return True
    if claim_q.kind == "population":
        if src_q.kind in ("population", "scaled"):
            return True
        if src_q.kind == "number" and src_q.value >= 10_000:
            return True
        return False
    if claim_q.kind == "scaled":
        return src_q.kind in ("scaled", "population") or (src_q.kind == "number" and src_q.value >= 1000)
    return src_q.kind == "number"


@dataclass
class Source:
    title: str
    kind: str                      # file | url | preprint | press | message | user_text | model_written | memory | note
    text: str
    date: str = ""
    url: str = ""
    aliases: tuple[str, ...] = ()  # bilingual names of the same encyclopedia entity; not part of the quoted text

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


_BRIDGES = (
    (re.compile(r"تاسست|تاسس|تاسيس|انشئت|انشئ|founded|established|inception", re.I), "تأسست تأسيس founded established"),
    (re.compile(r"(?<!\w)(?:ولد|ولدت|ولاده|ولادة|born|birth)(?!\w)", re.I), "ولد ولادة born birth"),
    (re.compile(r"توفي|وفاه|وفاة|died|death", re.I), "توفي وفاة died death"),
    (re.compile(r"سكان|نسمه|نسمة|population|residents|inhabitants|citizens", re.I), "سكان population residents"),
    (re.compile(r"نشر|صدرت|published|released|launched", re.I), "نشر published released"),
)


def evidence_keywords(src: Source, sentence: str) -> set[str]:
    """Keywords of one sentence; encyclopedia sentences about the same entity also get its bilingual name."""
    k = keywords(sentence)
    if not src.aliases:
        return k
    ns = _norm_ar(sentence)
    bridged = [b for pat, b in _BRIDGES if pat.search(ns)]
    names_here = any(
        _norm_ar(a) and re.search(r"(?<!\w)" + re.escape(_norm_ar(a)) + r"(?!\w)", ns)
        for a in src.aliases
    )
    # A sentence such as "Founded in 1976 ..." has the article's entity as its implied subject.
    implied = bool(re.match(r"\s*(?:founded|established|born|died|published|released|launched|incorporated|"
                            r"تأسست|تأسس|أنشئت|ولد|ولدت|توفي|توفيت|نشر|نُشر)(?!\w)", sentence, re.I))
    if (names_here or implied) and bridged:
        for a in src.aliases:
            k |= keywords(a)
        for b in bridged:
            k |= keywords(b)
    return k


def _same_encyclopedia_fact(clause: str, src: Source, sentence: str) -> bool:
    '''For encyclopedia evidence, a founding claim needs a founding sentence, a population claim a population one.'''
    if not src.aliases:
        return True
    nc, ns = _norm_ar(clause), _norm_ar(sentence)
    wanted = [bridge for bridge, _ in _BRIDGES[:4] if bridge.search(nc)]
    if not wanted:
        return True
    if not any(bridge.search(ns) for bridge in wanted):
        return False
    # The entity itself must be named or implied; a generic word alone is not enough.
    return bool(evidence_keywords(src, sentence) - keywords(sentence)) or any(
        _norm_ar(a) in ns for a in src.aliases if a
    )


def check_report(report: str, sources: list[Source]) -> list[LineCheck]:
    sent_index = [
        (src, s, evidence_keywords(src, s), extract_quantities(s))
        for src in sources
        for s in _sentences(src.text)
    ]
    out: list[LineCheck] = []
    for i, raw_line in enumerate((report or "").splitlines(), 1):
        clauses = split_clauses(raw_line)
        for clause in clauses:
            quants = extract_quantities(clause)
            if not quants:
                continue
            kw = keywords(clause)
            lc = LineCheck(i, clause.strip())
            seen_displays: set[str] = set()
            clause_index = [row for row in sent_index if _same_encyclopedia_fact(clause, row[0], row[1])]
            for q in quants:
                if q.display in seen_displays:
                    continue
                seen_displays.add(q.display)
                ev = [
                    src.ref()
                    for src, s, k, qs in clause_index
                    if src.is_evidence and len(kw & k) >= 1 and any(quantities_match(q, sq) for sq in qs)
                ]
                cl = [
                    src.ref()
                    for src, s, k, qs in clause_index
                    if not src.is_evidence and len(kw & k) >= 1 and any(quantities_match(q, sq) for sq in qs)
                ]
                related: list[tuple[Source, list[str]]] = []
                for src, s, k, qs in clause_index:
                    if len(kw & k) < 2:
                        continue
                    if any(quantities_match(q, sq) for sq in qs):
                        continue
                    compat = [sq.display for sq in qs if quantities_compatible_for_conflict(q, sq)]
                    if compat:
                        related.append((src, list(dict.fromkeys(compat))))
                if ev:
                    lc.numbers.append(NumberCheck(q.display, PROVEN, list(dict.fromkeys(ev))))
                elif cl:
                    lc.numbers.append(NumberCheck(q.display, CLAIM, list(dict.fromkeys(cl))))
                elif related:
                    other = list(dict.fromkeys(f"{src.ref()}: {', '.join(ns[:3])}" for src, ns in related))[:3]
                    lc.numbers.append(NumberCheck(q.display, CONFLICT, [], other))
                else:
                    lc.numbers.append(NumberCheck(q.display, NONE))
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
