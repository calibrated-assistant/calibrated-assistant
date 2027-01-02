"""Live commitment rules on Othman's replies (Allan's spec, 27 Dec 2026). Deterministic post-checks, no model call.

1. No decision buttons without a written source and reason: a trailing block of «◉ option» lines stays only when the
   reply above it names a source (المصدر) and a reason (السبب / لأنه). Otherwise the buttons are removed and the reply
   says why.
2. Never «ما في معلومات» about a number that is in memory: if Othman is asked for figures, says he has none, and the
   injected memory holds them, the reply is rebuilt from the memory file with its date, an explicit «no live source
   was checked» line, and a confidence of at most 70%.
3. Allan's gates are fixed (policy.ALLAN_GATES): sending in his name outside the templates, merging, publishing,
   deleting, spending, prices and partnerships happen only on his explicit word.
"""
from __future__ import annotations

import re

from . import calibration
from . import persistent_memory as pm
from . import daily_memory as dm
from . import friend

OPTION_MARK = "◉"
MEMORY_ONLY_CAP = calibration.UNRESOLVED_CONFLICT_CAP      # 0.70: memory figures not checked live this turn

_OPTION_LINE = re.compile(r"^\s*" + OPTION_MARK + r"\s*\S")
_CONF_LINE = re.compile(r"^\s*⚖️")
_HAS_SOURCE = re.compile(r"المصدر|مصدر[:ه]|\(من:|من:\s|\bsource\b", re.I)
_HAS_REASON = re.compile(r"السبب|سبب[:ه]|لأنه|لانه|لأن\s|\bbecause\b|\breason\b", re.I)
_NO_INFO = re.compile(
    r"ما\s*(?:في|فيه|عندي|لقيت)\s*(?:أي\s*)?(?:معلومات|معلومة|أرقام|ارقام|بيانات)|(?<![«\w])ما\s+بعرف(?!»|\s*[:：]?\s*\d)|"
    r"لا\s+(?:توجد|يوجد)\s+(?:معلومات|بيانات|أرقام)|\bno\s+(?:information|data|figures)\b|\bI\s+don'?t\s+know\b",
    re.I,
)
_ASKS_NUMBERS = re.compile(
    r"أرقام|ارقام|رقم|الدقة|دقة|التغطية|تغطية|محسوم|انحسم|brier|ece|الثقة|نسبة|\bnumbers?\b|\bstats\b|"
    r"\bcoverage\b|\baccuracy\b|\bresolved\b", re.I,
)


_WANTS_STRATEGY = re.compile(r"[اإ]ستراتيج|\bstrateg", re.I)
_WANTS_PATHS = re.compile(
    r"(?:اقترح|اعطيني|أعطيني|بدي|طلعلي|طلّعلي|شو)\s+(?:\S+\s+){0,2}(?:حلول|مسارات)|[إا]لهام|\bsolution\s+paths\b", re.I)
_WANTS_LESSON = re.compile(r"درس.{0,60}(?:حسم|محسوم|انحسم)|(?:حسم|انحسم).{0,60}درس|\blesson\b.{0,40}\bresol", re.I | re.S)


def wants_strategy(text: str) -> bool:
    return bool(_WANTS_STRATEGY.search(text or ""))


def wants_paths(text: str) -> bool:
    return bool(_WANTS_PATHS.search(text or ""))


def wants_lesson(text: str) -> bool:
    return bool(_WANTS_LESSON.search(text or ""))


def split_options(text: str) -> tuple[str, list[str], str]:
    """(body, option lines, trailing confidence line) of a reply."""
    lines = (text or "").rstrip().split("\n")
    conf = ""
    while lines and (not lines[-1].strip() or _CONF_LINE.match(lines[-1])):
        if lines[-1].strip() and not conf:
            conf = lines[-1]
        lines.pop()
    opts: list[str] = []
    while lines and _OPTION_LINE.match(lines[-1]):
        opts.insert(0, lines.pop())
    if len(opts) < 2:                        # one stray «◉» line is not a button block
        return text.rstrip() if not conf else "\n".join(lines + opts).rstrip(), [], conf
    return "\n".join(lines).rstrip(), opts, conf


def require_sourced_options(text: str, lang: str = "ar") -> str:
    """Keep decision buttons only when a source and a reason are written above them."""
    body, opts, conf = split_options(text)
    if not opts:
        return text
    if _HAS_SOURCE.search(body) and _HAS_REASON.search(body):
        return text
    # 28 Dec 2026: the web chat's button format puts both on each line («◉ ادمج | السبب: … | المصدر: …»); every
    # button carrying its own reason and source is just as sourced as a reason and source written above them.
    if all(_HAS_SOURCE.search(o) and _HAS_REASON.search(o) for o in opts):
        return text
    note = ("(شلت أزرار القرار لأنه ما في مصدر وسبب مكتوبين قبلها.)" if lang == "ar"
            else "(Decision buttons removed: no written source and reason above them.)")
    return "\n".join(x for x in (body, note, "", conf) if x is not None).strip()


def first_section_metrics(body: str) -> dict:
    """Named figures from ONE section: the first «##» section of the file that holds any (the newest report by the
    daily-memory layout), so figures from two snapshots of different dates are never mixed in one line."""
    parts = re.split(r"(?m)^##\s", body or "")
    for part in parts:
        m = pm.extract_named_metrics(part)
        if m:
            return m
    return {}


def _newest_metrics_block(memory_context: str) -> tuple[str, str, dict] | None:
    """(file, date label, metrics) from the newest dated memory block that holds named figures."""
    best = None
    for m in pm._MEM_BLOCK_RE.finditer(memory_context or ""):
        rel, date_raw, body = m.group(1).strip(), m.group(2).strip(), m.group(3)
        metrics = first_section_metrics(body)
        if not metrics:
            continue
        d = dm.parse_date(date_raw)
        key = (d.toordinal() if d else 0)
        if best is None or key > best[0]:
            best = (key, rel, date_raw, metrics)
    return None if best is None else best[1:]


def fix_false_no_info(question: str, answer: str, memory_context: str, *, lang: str = "ar",
                      live_checked: bool = False) -> tuple[str, float | None]:
    """Rebuild a «ما في معلومات» reply from memory when the memory holds the figures asked for.

    Returns (reply, confidence or None when unchanged)."""
    if not (answer and memory_context and _ASKS_NUMBERS.search(question or "") and _NO_INFO.search(answer)):
        return answer, None
    found = _newest_metrics_block(memory_context)
    if not found:
        return answer, None
    rel, date_label, metrics = found
    order = [k for k in pm._METRIC_ORDER if k in metrics]
    figures = "، ".join(f"{pm._METRIC_LABELS[k]} {metrics[k]}" for k in order)
    conf = min(MEMORY_ONLY_CAP, calibration.calibrate_confidence(0.75))
    if lang == "ar":
        lines = [f"حسب {rel} (آخر تحديث: {date_label}): {figures}.",
                 "هاي أرقام ملف الذاكرة بتاريخه، مش بالضرورة أرقام هاللحظة."]
        if not live_checked:
            lines.append("ما فحصت مصدر حي بهالرد.")
    else:
        lines = [f"From {rel} (last updated: {date_label}): {figures}.",
                 "These are the memory file's figures as of that date."]
        if not live_checked:
            lines.append("No live source was checked in this reply.")
    return "\n".join(lines) + "\n\n" + friend.conf_line(conf, lang), conf


_VISIBLE_CONF = re.compile(r"(ثقة\s*)(\d{1,3})(\s*[٪%])|(Confidence\s*)(\d{1,3})(%)")


def insert_before_conf(text: str, line: str) -> str:
    """Add `line` above the reply's last confidence line (or at the end when there is none)."""
    lines = (text or "").rstrip().split("\n")
    if lines and _VISIBLE_CONF.search(lines[-1]):
        body = "\n".join(lines[:-1]).rstrip()
        return f"{body}\n{line}\n\n{lines[-1]}".strip()
    return (text.rstrip() + "\n" + line).strip()


def visible_confidence(text: str) -> float | None:
    m = list(_VISIBLE_CONF.finditer(text or ""))
    if not m:
        return None
    g = m[-1]
    return int(g.group(2) or g.group(5)) / 100.0


def cap_conflict_confidence(text: str, lang: str = "ar") -> tuple[str, float | None]:
    """A reply with a conflict line never shows more than 70% and always says whether a live source was checked."""
    if "تعارض" not in (text or "") and "conflict" not in (text or "").lower():
        return text, None
    out = text
    if not re.search(r"(?:لم|ما)\s*(?:يُ?فحص|فحصت)\s*(?:أي\s*)?مصدر\s*حي|no live source", out, re.I):
        out = insert_before_conf(out, "ما فحصت مصدر حي بهالرد." if lang == "ar"
                                 else "No live source was checked in this reply.")
    cap = round(MEMORY_ONLY_CAP * 100)

    def rep(m):
        if m.group(2):
            return m.group(1) + str(min(int(m.group(2)), cap)) + m.group(3)
        return m.group(4) + str(min(int(m.group(5)), cap)) + m.group(6)
    out = _VISIBLE_CONF.sub(rep, out)
    c = visible_confidence(out)
    return out, c


def apply_all(question: str, reply: str, memory_context: str, *, lang: str = "ar",
              live_source_checked: bool = False) -> tuple[str, float | None]:
    """All live rules on one reply. Returns (reply, new confidence or None when the confidence did not change)."""
    new_conf = None
    if not live_source_checked:
        reply = pm.sanitize_false_live_source_claims(reply)  # the chat path never checks a live source itself
    reply, c = fix_false_no_info(question, reply, memory_context, lang=lang)
    new_conf = c if c is not None else new_conf
    if memory_context:
        reply = dm.enforce_source_date(reply, memory_context, lang=lang)
    reply = pm.clean_user_conflict_notes(reply, lang=lang)   # keep user-visible conflict notes short & path-free
    if not live_source_checked:
        reply, c = cap_conflict_confidence(reply, lang=lang)
        new_conf = c if c is not None else new_conf
    reply = require_sourced_options(reply, lang=lang)
    return reply, new_conf
