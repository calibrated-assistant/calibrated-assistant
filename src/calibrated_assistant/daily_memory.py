"""Dated daily memory (Allan's rule, 27 Dec 2026).

1. Every new daily report updates the project memory file (memory/projects/qants-mizan.md by default) with its
   date, the same day: the «آخر تحديث:» line, and one «## تقرير عثمان اليومي — DD/MM/YYYY» section. The report it
   replaces is kept as one dated line under «## أرقام أقدم», never silently dropped.
2. When Othman is asked for numbers, he names the date of their source, and never calls an earlier day's numbers
   «today's numbers». `enforce_source_date` is the deterministic guard on the answer: it rewrites «أرقام اليوم» /
   «today's numbers» to the source date when the source is older than today, and adds a source-date line when an
   answer quotes memory figures without any date.

Standard library only. Writes stay inside memory/ (persistent_memory.safe_memory_file) and refuse secrets.
"""
from __future__ import annotations

import os
import re
import tempfile
from datetime import date, datetime
from pathlib import Path

from . import clock
from . import persistent_memory as pm

DEFAULT_FILE = "projects/qants-mizan.md"
REPORT_HEADING = "تقرير عثمان اليومي"
OLDER_HEADING = "أرقام أقدم"

# label (Arabic), key, formatter
METRIC_LINES: tuple[tuple[str, str], ...] = (
    ("النسخة", "version"),
    ("انبعت", "sent"),
    ("انحسم", "resolved"),
    ("جاوب", "answered"),
    ("«ما بعرف»", "idk"),
    ("الدقة (من اللي جاوب عليهم)", "accuracy"),
    ("متوسط الثقة", "confidence"),
    ("التغطية", "coverage"),
    ("Brier", "brier"),
    ("خطأ المعايرة ECE", "ece"),
    ("غلط بثقة عالية (≥ 80%)", "high_conf_wrong"),
)
_PCT_KEYS = {"accuracy", "confidence", "coverage"}

_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(20\d{2})\b|\b(20\d{2})-(\d{1,2})-(\d{1,2})\b")
_TODAY_NUMBERS_RE = re.compile(
    r"(?:ال)?(?:[أا]رقام|[إا]حصائي?ات|نتائج|بيانات|تقرير)\s+(?:ال)?يوم|(?:ال)?[أا]رقام\s+هلّ?ق|(?:ال)?[أا]رقام\s+(?:ال)?حالي(?:ّة|ة)|"
    r"\btoday'?s\s+(?:numbers|figures|stats|results|data|report)\b|\bcurrent\s+(?:numbers|figures|stats)\b",
    re.I,
)
# Whole word only: «اليومي» (daily) and «اليومية» are not «اليوم» (today). Live test 28/12: «تقرير عثمان اليومي
# 27/12/2026» became «تقرير عثمان حسب 27/12/2026: ي 27/12/2026».
_AR_WORD = "ء-يً-ْ"
_NUMBERS_TODAY_RE = re.compile(
    r"(?<![" + _AR_WORD + r"])(?:اليوم|هلّ?ق|حالياً|حاليا)(?![" + _AR_WORD + r"])\s*[:：]?\s*(?=[^\n]{0,30}\d)"
)


class DailyMemoryError(ValueError):
    pass


def ddmmyyyy(d: date) -> str:
    return f"{d.day:02d}/{d.month:02d}/{d.year}"


def parse_date(text: str | None) -> date | None:
    """The first DD/MM/YYYY or YYYY-MM-DD date in `text`, or None."""
    m = _DATE_RE.search(text or "")
    if not m:
        return None
    try:
        if m.group(1):
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        return date(int(m.group(4)), int(m.group(5)), int(m.group(6)))
    except ValueError:
        return None


def _fmt(key: str, val) -> str:
    if isinstance(val, float) and key in _PCT_KEYS:
        return f"{val * 100:.1f}%" if val <= 1 else f"{val:.1f}%"
    if isinstance(val, float):
        return f"{val:.4f}"
    return str(val)


def report_section(report_date: date, metrics: dict, *, notes: list[str] | None = None, source: str = "") -> str:
    lines = [f"## {REPORT_HEADING} — {ddmmyyyy(report_date)}"]
    if source:
        lines.append(f"- المصدر: {source}")
    for label, key in METRIC_LINES:
        if key in metrics and metrics[key] is not None:
            lines.append(f"- {label}: {_fmt(key, metrics[key])}")
    for n in notes or []:
        lines.append(f"- {n}")
    return "\n".join(lines)


def _summary_line(section: str) -> str:
    """One dated line that keeps an old report's figures: «27/12/2026: انحسم 45، جاوب 18، ...»."""
    head = section.splitlines()[0] if section else ""
    d = parse_date(head)
    bits = []
    for ln in section.splitlines()[1:]:
        s = ln.strip().lstrip("-").strip()
        if not s or s.startswith("المصدر") or ":" not in s:
            continue
        k, v = s.split(":", 1)
        bits.append(f"{k.strip()} {v.strip()}")
    return f"- {ddmmyyyy(d) if d else 'بلا تاريخ'}: " + "، ".join(bits[:8])


_SECTION_RE = re.compile(r"(?ms)^##\s+(?P<title>[^\n]*)\n(?P<body>.*?)(?=^##\s|\Z)")


def apply_daily_report(text: str, report_date: date, metrics: dict, *, notes: list[str] | None = None,
                       source: str = "", now: datetime | None = None) -> str:
    """The memory file with today's report in place. Pure function (no I/O)."""
    new_section = report_section(report_date, metrics, notes=notes, source=source)
    if pm.find_secret_patterns(new_section):
        raise DailyMemoryError("refused: the report looks like it contains a secret")
    local = clock.today(now)
    stamp = (f"آخر تحديث: {ddmmyyyy(report_date)} حوالي {local:%H:%M} بتوقيت القدس. "
             f"مصدر الأرقام: {REPORT_HEADING} {ddmmyyyy(report_date)}. قبل ما تنقل أي رقم، اذكر تاريخ مصدره.")
    text = text or "# مشروع QANTS وميزان — الحالة الحالية\n"
    if pm._LAST_UPDATED_RE.search(text):
        text = re.sub(r"(?im)^[ \t]*(?:آخر|اخر)\s+تحديث\s*[:：][^\n]*$", stamp, text, count=1)
    else:
        lines = text.splitlines()
        insert_at = 1 if lines and lines[0].startswith("# ") else 0
        lines[insert_at:insert_at] = ["", stamp]
        text = "\n".join(lines)

    older: list[str] = []
    out_parts: list[str] = []
    last_end = 0
    placed = False
    for m in _SECTION_RE.finditer(text):
        title = m.group("title").strip()
        out_parts.append(text[last_end:m.start()])
        last_end = m.end()
        if title.startswith(REPORT_HEADING):
            old_date = parse_date(title)
            if old_date != report_date:            # same-day rerun just replaces; an older day becomes a line
                older.append(_summary_line(m.group(0).strip()))
            if not placed:
                out_parts.append(new_section + "\n\n")
                placed = True
            continue
        out_parts.append(m.group(0))
    out_parts.append(text[last_end:])
    text = "".join(out_parts)
    if not placed:                                  # first report: put it right after the header block
        first = _SECTION_RE.search(text)
        pos = first.start() if first else len(text)
        text = text[:pos].rstrip() + "\n\n" + new_section + "\n\n" + text[pos:].lstrip()
    if older:
        om = re.search(rf"(?m)^##\s+{OLDER_HEADING}[^\n]*\n", text)
        if om:
            text = text[:om.end()] + "\n".join(older) + "\n" + text[om.end():]
        else:
            sm = re.search(rf"(?ms)^##\s+{REPORT_HEADING}.*?(?=^##\s|\Z)", text)
            pos = sm.end() if sm else len(text)
            block = f"## {OLDER_HEADING} (للمقارنة بس، مش أرقام اليوم)\n" + "\n".join(older) + "\n\n"
            text = text[:pos] + block + text[pos:]
    return re.sub(r"\n{3,}", "\n\n", text).rstrip() + "\n"


def write_daily_report(report_date: date, metrics: dict, *, memory_dir=None, env=None, rel_path: str = DEFAULT_FILE,
                       notes: list[str] | None = None, source: str = "", now: datetime | None = None) -> Path:
    """Update the memory file on disk (atomic replace) and return its path."""
    mem_dir = pm.memory_root(env=env, memory_dir=memory_dir)
    mem_dir.mkdir(parents=True, exist_ok=True)
    path = pm.safe_memory_file(mem_dir, rel_path)
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    new = apply_daily_report(old, report_date, metrics, notes=notes, source=source, now=now)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".md")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(new)
    os.replace(tmp, path)
    if path.read_text(encoding="utf-8") != new:        # read back: the file must hold exactly what we wrote
        raise DailyMemoryError(f"read-back mismatch for {rel_path}")
    return path


def metrics_from_passport(data: dict) -> dict:
    """Daily-report metrics from a public Mizan passport (`mizan_get_passport` result)."""
    cur = (data or {}).get("current") or {}
    ov = cur.get("overall") or {}
    acc = (ov.get("accuracy") or {}).get("value")
    cov = (ov.get("coverage") or {}).get("value")
    return {
        "version": cur.get("agent_version"),
        "sent": ov.get("submitted"),
        "resolved": ov.get("resolved"),
        "answered": ov.get("answered_resolved"),
        "idk": ov.get("idk_resolved"),
        "accuracy": acc,
        "confidence": ov.get("mean_confidence"),
        "coverage": cov,
        "brier": ov.get("brier"),
        "ece": ov.get("expected_calibration_error"),
        "high_conf_wrong": ov.get("overconfident_wrong"),
    }


# ------------------------------------------------------------------ the answer guard

def memory_source_dates(memory_context: str) -> list[tuple[str, date | None]]:
    """(file, date) for every memory block in an injected memory prompt."""
    return [(m.group(1).strip(), parse_date(m.group(2))) for m in pm._MEM_BLOCK_RE.finditer(memory_context or "")]


def _has_metrics(text: str) -> bool:
    return bool(pm.extract_named_metrics(text or ""))


def enforce_source_date(answer: str, memory_context: str, *, lang: str = "ar", now: datetime | None = None) -> str:
    """Make an answer that quotes memory figures say WHEN they are from.

    * If the newest dated memory source is older than today and the answer calls its figures today's, the «today»
      wording is replaced by the source date.
    * If the answer quotes metrics and names no date at all, one line with the source date is added.
    Answers without metrics, or without a memory context, are returned unchanged.
    """
    if not answer or not memory_context or not _has_metrics(answer):
        return answer
    dated = [(f, d) for f, d in memory_source_dates(memory_context) if d]
    if not dated:
        return answer
    rel, src = max(dated, key=lambda x: x[1])
    today = clock.today(now).date()
    label = ddmmyyyy(src)
    out = answer
    if src < today:
        def _today_phrase(m: re.Match) -> str:
            g = m.group(0)
            if lang == "ar":
                if "حصائ" in g:
                    return f"إحصائيات {label}"
                if "نتائج" in g:
                    return f"نتائج {label}"
                if "بيانات" in g:
                    return f"بيانات {label}"
                if "تقرير" in g:
                    return f"تقرير {label}"
                return f"أرقام {label}"
            return f"the {label} figures"
        out = _TODAY_NUMBERS_RE.sub(_today_phrase, out)
        repl_today = f"حسب {label}: " if lang == "ar" else f"as of {label}: "

        def _today_word(m: re.Match) -> str:
            # Leave «اليوم (DD/MM/YYYY)» only when the parenthesised date IS actually today; if it is an
            # older date like «إحصائيات اليوم (27/12/2026)» on 30/12, rewrite «اليوم» so stale stats are
            # never called today's.
            rest = out[m.end():].lstrip()
            if rest.startswith("("):
                dm_match = _DATE_RE.match(rest[1:].lstrip())
                if dm_match:
                    d_in_parens = parse_date(dm_match.group(0))
                    if d_in_parens == today:
                        return m.group(0)
                    return ("بتاريخ " if lang == "ar" else "as of ")
            return repl_today
        out = _NUMBERS_TODAY_RE.sub(_today_word, out)
    stated = [d for d in (parse_date(m.group(0)) for m in _DATE_RE.finditer(out)) if d]
    if stated and max(stated) < src:          # the reply quotes an older date than the newest memory file
        from .answer_rules import insert_before_conf
        note = (f"⚠️ ملف الذاكرة فيه أرقام أحدث بتاريخ {label} ({rel})." if lang == "ar"
                else f"⚠️ The memory file has newer figures dated {label} ({rel}).")
        return insert_before_conf(out, note)
    if not stated:
        if lang == "ar":
            tail = f"📅 مصدر الأرقام: {rel} بتاريخ {label}"
            tail += " (مش اليوم، والفحص الحي ممكن يكون تغيّر)." if src < today else " (اليوم)."
        else:
            tail = f"📅 Source of these figures: {rel}, dated {label}" + (" (not today)." if src < today else " (today).")
        from .answer_rules import insert_before_conf
        out = insert_before_conf(out, tail)
    return out
