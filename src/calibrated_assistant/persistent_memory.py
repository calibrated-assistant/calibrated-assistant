"""Persistent markdown memory loader for Othman's normal chat.

Reads 'memory/owner.md' (always) and only relevant 'memory/projects/*.md' files
from Othman's work folder ('OTHMAN_WORK_DIR/memory', or an explicit 'memory_dir').

Design rules (Allan's spec, 26 Dec 2026):
1. Always load 'memory/owner.md'; load only relevant 'memory/projects/*.md' files
   matched to the question (and for broad pending-approval queries, extract the
   '## ينتظر قرار Allan' sections across project files).
2. Enforce explicit per-file and total character limits; never silently truncate —
   always emit a visible warning in the injected context and logs.
3. Surface each file's 'آخر تحديث:' date; instruct Othman to cite the date for every
   number and never state undated numbers with high confidence.
4. Explicit conflict precedence: live source > newest memory file > library lesson;
   state conflicts explicitly instead of silently picking one.
5. Answer pending-approval questions («شو مستني موافقتي») from the explicit
   '## ينتظر قرار Allan' section; if empty, say it is empty as of its last-updated
   date — never claim «ما في إشي» at 95% confidence.
6. Strict path boundary: ONLY '.md' files resolving inside 'memory/' (no '..', no
   escaping symlinks, no files outside 'memory/'), plus a secret guard that blocks
   injecting any file containing secret/token/key patterns.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import calibration, policy

log = logging.getLogger(__name__)

MAX_FILE_CHARS = 3500
MAX_TOTAL_CHARS = 9000
MAX_PROJECT_FILES = 3
PENDING_HEADING = "ينتظر قرار Allan"

_PENDING_QUERY_RE = re.compile(
    r"(?:مستني|ينتظر|بانتظار|تنتظر|ناطر)\s+(?:موافقت|قرار)"
    r"|(?:شو|ايش|إيش|ماذا|ما\s+الذي)\s+(?:مستني|ينتظر|بانتظار|معل[قّ]ة?)"
    r"|(?:قرارات|موافقات)\s+معل[قّ]ة?"
    r"|(?:شو|ايش|إيش)\s+(?:علي|لازم)\s+(?:أوافق|اوافق|أقرر|اقرر)"
    r"|\b(?:pending\s+approvals?|waiting\s+for\s+my\s+(?:approval|decision)|"
    r"awaiting\s+(?:my\s+)?(?:approval|decision)|needs?\s+my\s+(?:approval|decision))\b",
    re.I,
)

_NON_APPROVAL_INTENT_RE = re.compile(
    r"(?:ارقام|أرقام|احصائيات|إحصائيات|تغطيه|تغطية|دقه|دقة|سعر|اسعار|أسعار|وضع|حاله|حالة|اخبار|أخبار|تقرير)"
    r"|\b(?:brier|ece|stats|numbers|metrics|price|prices|status|report|coverage|accuracy)\b",
    re.I,
)

_DATE_TOKEN_RE = re.compile(r"\b(?:20\d{2}-\d{1,2}-\d{1,2}|\d{1,2}/\d{1,2}/20\d{2}|\d{1,2}/\d{1,2})\b")
_NUMBER_RE = re.compile(r"(?<![\w.])\d+(?:\.\d+)?%?(?![\w.])")
_MEM_BLOCK_RE = re.compile(
    r"\[ملف ذاكرة:\s*([^\]|]+?)\s*\|\s*آخر تحديث:\s*([^\]]+?)\]\n(.*?)(?=\n\[ملف ذاكرة:|\n===\s|\Z)",
    re.S,
)
_STRONG_DOMAIN_TOKENS = frozenset({
    "ميزان", "mizan", "qants", "كانتس", "brier", "ece",
    "عثمان", "othman", "wyloza", "ويلوزا", "رادار", "الرادار",
})
_CONFLICT_ACK_RE = re.compile(
    r"(?:تعارض|اختلاف|خلاف|متعارض|مقابل|مقارنه|مقارنة|اقدم|أقدم|بينما|بدل|حسب درس|درس المكتبه|درس المكتبة)"
    r"|\b(?:conflict|differ|differs|different|older|whereas|compared|versus|vs\.?|discrepancy)\b",
    re.I,
)

_LAST_UPDATED_RE = re.compile(
    r"(?:آخر\s+تحديث|اخر\s+تحديث|Last\s+updated)\s*[:：]\s*([^\n]+)",
    re.I,
)

_PENDING_SECTION_RE = re.compile(
    r"(?im)^##\s+ينتظر\s+قرار\s+Allan\b[^\n]*(?:\n(.*?))?(?=^##\s+|\Z)",
    re.S,
)

_STOPWORDS = frozenset({
    "مشروع", "الحالة", "الحالية", "ملف", "ذاكرة", "المالك", "قرار", "قرارات",
    "تحديث", "آخر", "اخر", "اليوم", "عن", "في", "من", "على", "إلى", "الى",
    "ما", "شو", "كيف", "وين", "هل", "هذا", "هذه", "هاد", "هاي", "مع", "بس",
    "the", "and", "for", "with", "project", "status", "current", "file", "memory",
})

_ALIAS_GROUPS: dict[str, set[str]] = {
    "qants-mizan": {
        "qants", "mizan", "ميزان", "كانتس", "جواز", "passport", "brier", "ece",
        "تغطية", "معايرة", "الطقس", "العدادات", "عدّادات", "future_event",
    },
    "othman": {
        "othman", "عثمان", "رادار", "الرادار", "التعلم الذاتي", "طابور التدريب",
        "المكتبة", "pr #40", "pr40", "othman.wyloza.com",
    },
    "wyloza": {
        "wyloza", "ويلوزا", "shopify", "شوبيفاي", "المتجر", "متجر",
    },
}

MEMORY_RULES_PROMPT = (
    "=== قواعد استخدام الذاكرة الدائمة (إلزامية) ===\n"
    "1. أولوية المصادر عند التعارض: المصدر الحي أولاً > ملف الذاكرة الأحدث تاريخاً > درس المكتبة آخراً. "
    "إذا تعارض ملف الذاكرة مع درس في المكتبة أو مع مصدر حي، اذكر التعارض صراحةً مع تاريخ كل نسخة، "
    "ولا تختر نسخة بصمت.\n"
    "2. التواريخ والأرقام: اذكر دائماً تاريخ «آخر تحديث» لأي رقم أو حالة تذكرها من الذاكرة. "
    "أي رقم بلا تاريخ لا يُقال بثقة عالية. وإذا لم يتوفر فحص حي لحظي في هذه المحادثة، "
    "اعترف صراحةً بحدود تاريخ آخر تحديث وخفّض الثقة المعلنة (لا ترفع الثقة لـ 90–95% لأرقام غير مفحوصة حياً).\n"
    "3. أسئلة الموافقات المعلّقة («شو مستني موافقتي» / «ينتظر قراري»): أجب حصراً من قسم "
    "«## ينتظر قرار Allan» في ملفات المشاريع. إذا كان القسم فارغاً، قل إنه فارغ حسب تاريخ آخر تحديث للملف — "
    "لا تقل «ما في إشي» بثقة 95%.\n"
    "4. الأمان: لا تُحفظ ولا تُذكر أي كلمات سر أو رموز تحقق أو توكنات أو بيانات بطاقات أبداً.\n"
    "5. تاريخ الأرقام (قاعدة علان 27/12/2026): لما تنسأل عن الأرقام، اذكر تاريخ مصدرها صراحة "
    "(مثلاً «أرقام تقرير 27/12/2026»). ممنوع تسمّي أرقام أمس أو أي يوم قبل «أرقام اليوم». "
    "إذا آخر مصدر مش من اليوم، قول هيك واقترح فحص حي.\n"
    "6. بوابات علان الثابتة: الإرسال باسمه خارج القوالب، الدمج، النشر، الحذف، الصرف، الأسعار والشراكات، "
    "كلها بكلمته الصريحة بس. ما تقول إنك عملت وحدة منها. وما تحط أزرار قرار بدون مصدر وسبب مكتوبين قبلها، "
    "وما تقول «ما في معلومات» عن رقم موجود بالذاكرة."
)


class MemoryPathError(ValueError):
    """Raised when a requested memory file escapes the allowed memory/ directory."""


@dataclass
class MemoryFile:
    rel_path: str
    slug: str
    title: str
    last_updated: str | None
    text: str
    truncated: bool = False
    original_chars: int = 0
    blocked_secret: bool = False
    pending_found: bool = False
    pending_body: str = ""
    file_warnings: list[str] = field(default_factory=list)


@dataclass
class PendingGroup:
    rel_path: str
    title: str
    last_updated: str | None
    items: list[str] = field(default_factory=list)
    section_found: bool = False
    blocked_secret: bool = False


@dataclass
class MemoryContext:
    prompt: str = ""
    loaded_files: list[str] = field(default_factory=list)
    pending_files: list[str] = field(default_factory=list)
    pending_groups: list[PendingGroup] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    is_pending_query: bool = False
    is_pure_pending_query: bool = False
    blocked_files: list[str] = field(default_factory=list)
    truncated_files: list[str] = field(default_factory=list)
    total_truncated: bool = False
    total_chars: int = 0


def normalize_text(text: str) -> str:
    """Normalize Arabic/Latin text for lightweight keyword matching."""
    t = (text or "").lower()
    t = re.sub(r"[\u064B-\u065F\u0670\u0640]", "", t)  # strip diacritics + tatweel
    t = t.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
    t = t.replace("ة", "ه").replace("ى", "ي")
    return t


def _tokens(text: str) -> set[str]:
    norm = normalize_text(text)
    raw = re.findall(r"[a-z0-9\u0621-\u064a]+", norm)
    return {tok for tok in raw if len(tok) >= 3 and tok not in _STOPWORDS}


def memory_root(env=None, memory_dir: Path | str | None = None) -> Path:
    """Return the path to the persistent memory/ directory without creating it."""
    if memory_dir is not None:
        return Path(memory_dir).expanduser()
    env = os.environ if env is None else env
    work = Path(env.get("OTHMAN_WORK_DIR") or (Path.home() / "Desktop" / "Othman" / "work")).expanduser()
    return work / "memory"


def safe_memory_file(mem_dir: Path, rel_path: str | Path, *, require_exists: bool = False) -> Path:
    """Resolve rel_path strictly inside mem_dir and require .md suffix.

    Rejects '..' traversal, absolute paths outside mem_dir, symlinks escaping
    mem_dir, and non-markdown files.
    """
    raw_str = str(rel_path or "").strip()
    if not raw_str:
        raise MemoryPathError("empty memory path")
    root = mem_dir.expanduser().resolve()
    raw = Path(raw_str)
    candidate = raw if raw.is_absolute() else root / raw
    try:
        resolved = candidate.resolve()
    except OSError as e:
        raise MemoryPathError(f"cannot resolve memory path: {e}") from e
    try:
        rel = resolved.relative_to(root)
    except ValueError as e:
        raise MemoryPathError(f"path escapes memory/ directory: {raw_str}") from e
    if not rel.parts:
        raise MemoryPathError("path points to memory/ directory itself")
    if resolved.suffix.lower() != ".md":
        raise MemoryPathError(f"only .md files are allowed under memory/: {rel.as_posix()}")
    if require_exists and not resolved.is_file():
        raise MemoryPathError(f"memory file not found: {rel.as_posix()}")
    return resolved


def find_secret_patterns(text: str) -> list[str]:
    """Return labels of all secret/credential patterns found via policy.py."""
    return policy.secret_kinds(text)


def extract_last_updated(text: str) -> str | None:
    """Extract the 'آخر تحديث:' (or 'Last updated:') date string from a memory file."""
    m = _LAST_UPDATED_RE.search(text or "")
    if not m:
        return None
    val = m.group(1).strip()
    for sep in (". ", "، "):
        if sep in val and len(val) > 60:
            val = val.split(sep, 1)[0].strip()
            break
    return val.rstrip(".")[:100] or None


def extract_title(text: str, fallback: str) -> str:
    for line in (text or "").splitlines():
        s = line.strip()
        if s.startswith("# "):
            return s[2:].strip()
    return fallback


def extract_pending_section(text: str) -> tuple[bool, str]:
    """Extract the body of '## ينتظر قرار Allan'. Returns (section_found, cleaned_body)."""
    m = _PENDING_SECTION_RE.search(text or "")
    if not m:
        return False, ""
    body_raw = m.group(1) or ""
    lines = [ln.rstrip() for ln in body_raw.splitlines() if ln.strip() and ln.strip() not in ("-", "*")]
    return True, "\n".join(lines).strip()


def extract_pending_items(pending_body: str) -> list[str]:
    """Parse every individual pending item from a '## ينتظر قرار Allan' body without dropping any."""
    items: list[str] = []
    for raw_line in (pending_body or "").splitlines():
        line = raw_line.strip()
        if not line or line in ("-", "*", "•", "---", "***"):
            continue
        m = re.match(r"^(?:[-*•]\s+|\d+[.)]\s+)(.+)$", line)
        if m:
            items.append(m.group(1).strip())
        elif items and raw_line.startswith(("  ", "\t")):
            items[-1] = f"{items[-1]} {line}"
        else:
            items.append(line)
    return items


def is_pending_approval_query(question: str) -> bool:
    """Return True when the user asks what is waiting for Allan's approval/decision."""
    return bool(_PENDING_QUERY_RE.search(normalize_text(question)))


def is_pure_pending_approval_query(question: str) -> bool:
    """True when the question asks ONLY about pending approvals (no other metrics/status requested).

    Pure approval queries must be answered strictly from '## ينتظر قرار Allan' sections
    without pulling external research papers, library lessons, or full project files.
    """
    norm = normalize_text(question)
    if not _PENDING_QUERY_RE.search(norm):
        return False
    return not bool(_NON_APPROVAL_INTENT_RE.search(norm))


def load_memory_file(
    mem_dir: Path,
    rel_path: str | Path,
    *,
    max_file_chars: int = MAX_FILE_CHARS,
) -> tuple[MemoryFile | None, list[str]]:
    """Safely load one markdown file from inside mem_dir."""
    warnings: list[str] = []
    resolved = safe_memory_file(mem_dir, rel_path, require_exists=True)
    root = mem_dir.expanduser().resolve()
    rel_posix = f"memory/{resolved.relative_to(root).as_posix()}"
    try:
        raw = resolved.read_text(encoding="utf-8", errors="replace").strip()
    except OSError as e:
        w = f"⚠️ تعذّر قراءة ملف الذاكرة {rel_posix}: {type(e).__name__}"
        log.warning("memory file unreadable (%s): %s", rel_posix, type(e).__name__)
        return None, [w]

    secret_hits = find_secret_patterns(raw)
    if secret_hits:
        w = (
            f"⚠️ تم حجب ملف الذاكرة {rel_posix} لأنه يحتوي على نمط يشبه سرّاً أو مفتاحاً "
            f"({', '.join(secret_hits)}) — يُمنع حفظ الأسرار في ملفات الذاكرة."
        )
        log.warning("blocked memory file %s due to secret pattern(s): %s", rel_posix, ",".join(secret_hits))
        return MemoryFile(
            rel_path=rel_posix,
            slug=resolved.stem,
            title=resolved.stem,
            last_updated=None,
            text="",
            original_chars=len(raw),
            blocked_secret=True,
            file_warnings=[w],
        ), [w]

    last_updated = extract_last_updated(raw)
    if not last_updated:
        w = f"⚠️ ملف الذاكرة {rel_posix} لا يحتوي على تاريخ «آخر تحديث:» — لا تعتمد على أرقامه بثقة عالية."
        warnings.append(w)
        log.warning("memory file missing last-updated date: %s", rel_posix)

    pending_found, pending_body = extract_pending_section(raw)
    orig_len = len(raw)
    truncated = False
    body = raw
    if orig_len > max_file_chars:
        truncated = True
        body = (
            raw[:max_file_chars].rstrip()
            + f"\n\n⚠️ [تنبيه حجم: تم قصّ ملف {rel_posix} لأن حجمه {orig_len} حرف يتجاوز الحد الأقصى ({max_file_chars} حرف).]"
        )
        w = f"⚠️ ملف الذاكرة {rel_posix} تجاوز حد الحجم ({orig_len} > {max_file_chars} حرف) وتم قصّه."
        warnings.append(w)
        log.warning("memory file %s exceeded max_file_chars (%d > %d)", rel_posix, orig_len, max_file_chars)

    return MemoryFile(
        rel_path=rel_posix,
        slug=resolved.stem,
        title=extract_title(raw, resolved.stem),
        last_updated=last_updated,
        text=body,
        truncated=truncated,
        original_chars=orig_len,
        blocked_secret=False,
        pending_found=pending_found,
        pending_body=pending_body,
        file_warnings=list(warnings),
    ), warnings


def list_project_files(
    mem_dir: Path,
    *,
    max_file_chars: int = MAX_FILE_CHARS,
) -> tuple[list[MemoryFile], list[str]]:
    """Load all safe .md files under memory/projects/."""
    projects_dir = mem_dir / "projects"
    if not projects_dir.is_dir():
        return [], []
    root = mem_dir.expanduser().resolve()
    try:
        projects_dir.resolve().relative_to(root)
    except ValueError:
        w = "⚠️ تم رفض مجلد memory/projects/ لأنه يشير خارج نطاق memory/."
        log.warning("rejected projects/ directory escaping memory/: %s", projects_dir)
        return [], [w]
    loaded: list[MemoryFile] = []
    warnings: list[str] = []
    for entry in sorted(projects_dir.iterdir(), key=lambda p: p.name.lower()):
        if entry.suffix.lower() != ".md":
            continue
        try:
            mf, ws = load_memory_file(mem_dir, Path("projects") / entry.name, max_file_chars=max_file_chars)
        except MemoryPathError as e:
            w = f"⚠️ تم رفض ملف خارج نطاق memory/: {entry.name} ({e})"
            warnings.append(w)
            log.warning("rejected unsafe project memory file %s: %s", entry.name, e)
            continue
        if mf is not None:
            loaded.append(mf)
        else:
            warnings.extend(ws)
    return loaded, warnings


def _project_relevance_score(question_norm: str, q_tokens: set[str], proj: MemoryFile) -> int:
    score = 0
    slug_norm = normalize_text(proj.slug)
    slug_parts = {p for p in re.split(r"[-_\s]+", slug_norm) if len(p) >= 3}
    for part in slug_parts:
        if part in question_norm:
            score += 4

    aliases = _ALIAS_GROUPS.get(proj.slug.lower(), set())
    for alias in aliases:
        a_norm = normalize_text(alias)
        if a_norm and a_norm in question_norm:
            score += 3

    title_tokens = _tokens(proj.title)
    overlap = q_tokens & title_tokens
    score += 2 * len(overlap)
    return score


def select_project_files(
    question: str,
    projects: list[MemoryFile],
    *,
    max_files: int = MAX_PROJECT_FILES,
) -> tuple[list[MemoryFile], list[str]]:
    """Select only the project files relevant to question, capped at max_files."""
    q_norm = normalize_text(question)
    q_tokens = _tokens(question)
    scored: list[tuple[int, MemoryFile]] = []
    for proj in projects:
        s = _project_relevance_score(q_norm, q_tokens, proj)
        if s > 0:
            scored.append((s, proj))
    scored.sort(key=lambda item: (-item[0], item[1].slug))
    warnings: list[str] = []
    if len(scored) > max_files:
        skipped = [p.rel_path for _, p in scored[max_files:]]
        w = (
            f"⚠️ تم اختيار أبرز {max_files} ملفات مشاريع فقط من أصل {len(scored)} مطابقة للسؤال "
            f"(المستبعدة: {', '.join(skipped)})."
        )
        warnings.append(w)
        log.warning("capped relevant project memory files to %d of %d", max_files, len(scored))
    return [p for _, p in scored[:max_files]], warnings


def _format_file_block(mf: MemoryFile) -> str:
    date_label = mf.last_updated or "غير محدد — تحذير: بلا تاريخ"
    if mf.blocked_secret:
        return (
            f"[ملف ذاكرة: {mf.rel_path} | محجوب أمنياً]\n"
            "⚠️ تم حجب هذا الملف لاحتوائه على نمط يشبه سرّاً أو مفتاحاً."
        )
    return f"[ملف ذاكرة: {mf.rel_path} | آخر تحديث: {date_label}]\n{mf.text}"


def _format_pending_digest(projects: list[MemoryFile]) -> str:
    lines = [f"=== قسم «{PENDING_HEADING}» من ملفات المشاريع ==="]
    if not projects:
        lines.append("لا توجد ملفات مشاريع داخل memory/projects/ حالياً.")
        return "\n".join(lines)
    any_item = False
    for p in projects:
        date_label = p.last_updated or "غير محدد"
        if p.blocked_secret:
            lines.append(f"- {p.rel_path} (محجوب أمنياً — لا يمكن قراءته)")
            continue
        if p.pending_found and p.pending_body:
            any_item = True
            lines.append(f"### {p.title} ({p.rel_path} | آخر تحديث: {date_label})")
            lines.append(p.pending_body)
        elif p.pending_found:
            lines.append(
                f"### {p.title} ({p.rel_path} | آخر تحديث: {date_label})\n"
                f"(فارغ — لا توجد بنود تحت «{PENDING_HEADING}» حسب آخر تحديث {date_label})"
            )
        else:
            lines.append(
                f"### {p.title} ({p.rel_path} | آخر تحديث: {date_label})\n"
                f"(لا يوجد قسم «{PENDING_HEADING}» في هذا الملف حسب آخر تحديث {date_label})"
            )
    if not any_item:
        lines.append(
            "ملاحظة: قسم «ينتظر قرار Allan» فارغ في جميع ملفات المشاريع حسب تواريخ آخر تحديث المذكورة أعلاه — "
            "اذكر ذلك مع التاريخ ولا تقل «ما في إشي» بثقة عالية."
        )
    lines.append(
        "قواعد الإجابة على سؤال الموافقات: أجب حصراً من قسم «ينتظر قرار Allan» أعلاه، "
        "واذكر جميع البنود المعلّقة مع تاريخ آخر تحديث لكل ملف، "
        "ولا تسحب أو تستشهد بأي أوراق بحثية أو دروس مكتبة أو ملفات خارجية."
    )
    return "\n".join(lines)


def format_pending_answer(
    ctx: MemoryContext,
    *,
    lang: str = "ar",
    alpha: float = calibration.MIZAN_ALPHA,
) -> tuple[str, float]:
    """Deterministically render ALL items from '## ينتظر قرار Allan' across every project file.

    Guarantees 1-to-1 item completeness (no LLM summarization or dropping) and applies Mizan
    calibrator shrinkage (alpha = 0.672) to the declared confidence.
    """
    from . import friend

    groups = ctx.pending_groups
    total_items = sum(len(g.items) for g in groups if not g.blocked_secret)
    has_missing_date = any(not g.last_updated and not g.blocked_secret for g in groups)
    has_blocked = any(g.blocked_secret for g in groups)

    if total_items > 0:
        raw_conf = 0.70 if (has_missing_date or has_blocked) else 0.85
    else:
        raw_conf = 0.65 if (has_missing_date or has_blocked) else 0.75
    conf = friend.pct_text(calibration.calibrate_confidence(raw_conf, alpha=alpha)) / 100.0

    lines: list[str] = []
    if lang == "ar":
        if total_items == 0:
            checked = [
                f"{g.title} (آخر تحديث: {g.last_updated or 'غير محدد'})"
                for g in groups
                if not g.blocked_secret
            ]
            if checked:
                lines.append(
                    f"قسم «{PENDING_HEADING}» فارغ حالياً في ملفات المشاريع المفحوصة: "
                    + "، ".join(checked)
                    + "."
                )
            else:
                lines.append(f"لا توجد ملفات مشاريع مقروءة لقسم «{PENDING_HEADING}» حالياً.")
        else:
            count_label = "بند واحد" if total_items == 1 else ("بندان" if total_items == 2 else f"{total_items} بنود")
            lines.append(f"البنود المعلّقة في قسم «{PENDING_HEADING}» ({count_label}):")
            n = 0
            for g in groups:
                if g.blocked_secret or not g.items:
                    continue
                date_label = g.last_updated or "غير محدد"
                lines.append("")
                lines.append(f"{g.title} (آخر تحديث: {date_label}):")
                for item in g.items:
                    n += 1
                    lines.append(f"- {item}")                  # bullet n (the options below count them)
                    # «[بند n]» keeps every item's source line distinct, so dedupe_lines never drops a repeated
                    # source/reason line (live test 28/12: items 3 and 7 lost theirs).
                    lines.append(f"   [بند {n}] المصدر: {g.rel_path} (آخر تحديث: {date_label}) · السبب: {pending_reason(item)}")
        for g in groups:
            if g.blocked_secret:
                lines.append("")
                lines.append(f"⚠️ تم حجب {g.rel_path} أمنياً لاحتوائه على نمط يشبه سرّاً أو مفتاحاً.")
    else:
        if total_items == 0:
            lines.append(f"The «{PENDING_HEADING}» section is currently empty across all checked project files.")
        else:
            lines.append(f"Pending items in «{PENDING_HEADING}» ({total_items} total):")
            for g in groups:
                if g.blocked_secret or not g.items:
                    continue
                date_label = g.last_updated or "unspecified"
                lines.append("")
                lines.append(f"{g.title} (last updated: {date_label}):")
                for item in g.items:
                    lines.append(f"- {item}")
        for g in groups:
            if g.blocked_secret:
                lines.append("")
                lines.append(f"⚠️ Blocked {g.rel_path} due to a secret/token pattern.")

    if lang == "ar" and total_items > 0:          # one-tap decisions, each tied to a numbered item with its source
        lines.append("")
        lines += [f"◉ بدي أقرر بالبند {i} | السبب: بيستنى كلمتك | المصدر: {src}"
                  for i, src in pending_item_sources(groups)]
        lines.append("◉ أجّل الكل هلّق | السبب: ما بيتغيّر إشي لحد ما تقرر | المصدر: memory/projects (قسم «ينتظر قرار Allan»)")
    body = "\n".join(lines).strip()
    return f"{body}\n\n{friend.conf_line(conf, lang)}", conf


_REASON_RULES = (
    (re.compile(r"دمج|\bmerge"), "الدمج بوابة بإيدك، وما بيصير بدون كلمتك"),
    (re.compile(r"نشر|بناء|rebuild|deploy|السيرفر"), "النشر وإعادة البناء بوابة بإيدك"),
    (re.compile(r"حذف|احذف|\bdelete"), "الحذف بوابة بإيدك"),
    (re.compile(r"صرف|دفع|اشتراك|\bspend|\bpay"), "الصرف بوابة بإيدك"),
    (re.compile(r"سعر|أسعار|شراك"), "الأسعار والشراكات بوابة بإيدك"),
    (re.compile(r"موافق|قرار|تفعيل|مطفي"), "مكتوب بالملف إنه مستني موافقتك أو قرارك"),
)


def pending_item_sources(groups) -> list[tuple[int, str]]:
    """(item number, «file · آخر تحديث date») for every pending item, in the order the list numbers them."""
    out: list[tuple[int, str]] = []
    n = 0
    for g in groups:
        if g.blocked_secret or not g.items:
            continue
        for _item in g.items:
            n += 1
            out.append((n, f"{g.rel_path} · آخر تحديث {g.last_updated or 'غير محدد'}"))
    return out


def pending_reason(item: str) -> str:
    """Why an item waits for Allan, from its own words (never invented)."""
    for pat, why in _REASON_RULES:
        if pat.search(item or ""):
            return why
    return "مسجّل تحت «ينتظر قرار Allan» بالملف"


def build_memory_context(
    question: str,
    *,
    memory_dir: Path | str | None = None,
    env=None,
    max_file_chars: int = MAX_FILE_CHARS,
    max_total_chars: int = MAX_TOTAL_CHARS,
    max_project_files: int = MAX_PROJECT_FILES,
) -> MemoryContext:
    """Build the persistent-memory prompt block for one chat turn.

    Returns an empty MemoryContext if the memory/ directory does not exist.
    """
    mem_dir = memory_root(env=env, memory_dir=memory_dir)
    if not mem_dir.is_dir():
        return MemoryContext()

    warnings: list[str] = []
    loaded_files: list[str] = []
    pending_files: list[str] = []
    blocked_files: list[str] = []
    truncated_files: list[str] = []
    blocks: list[str] = []

    # 1. Always read memory/owner.md if present
    owner_candidate = mem_dir / "owner.md"
    if owner_candidate.exists() or owner_candidate.is_symlink():
        try:
            owner_mf, ws = load_memory_file(mem_dir, "owner.md", max_file_chars=max_file_chars)
            warnings.extend(ws)
            if owner_mf is not None:
                blocks.append(_format_file_block(owner_mf))
                if owner_mf.blocked_secret:
                    blocked_files.append(owner_mf.rel_path)
                else:
                    loaded_files.append(owner_mf.rel_path)
                if owner_mf.truncated:
                    truncated_files.append(owner_mf.rel_path)
        except MemoryPathError as e:
            w = f"⚠️ تم رفض memory/owner.md لأنه خارج نطاق memory/: {e}"
            warnings.append(w)
            log.warning("rejected owner.md: %s", e)

    # 2. Load relevant memory/projects/*.md (and/or pending-approval sections)
    projects, proj_warnings = list_project_files(mem_dir, max_file_chars=max_file_chars)
    warnings.extend(proj_warnings)

    pending_q = is_pending_approval_query(question)
    pure_pending_q = is_pure_pending_approval_query(question)

    seen_warn_paths: set[str] = set()
    if not pure_pending_q:
        relevant_projects, sel_warnings = select_project_files(question, projects, max_files=max_project_files)
        warnings.extend(sel_warnings)
        for proj in relevant_projects:
            blocks.append(_format_file_block(proj))
            warnings.extend(proj.file_warnings)
            seen_warn_paths.add(proj.rel_path)
            if proj.blocked_secret:
                blocked_files.append(proj.rel_path)
            else:
                loaded_files.append(proj.rel_path)
            if proj.truncated:
                truncated_files.append(proj.rel_path)

    pending_groups: list[PendingGroup] = []
    if pending_q:
        for p in projects:
            if p.rel_path not in seen_warn_paths:
                warnings.extend(p.file_warnings)
                if p.blocked_secret and p.rel_path not in blocked_files:
                    blocked_files.append(p.rel_path)
                if p.truncated and p.rel_path not in truncated_files:
                    truncated_files.append(p.rel_path)
            pending_groups.append(
                PendingGroup(
                    rel_path=p.rel_path,
                    title=p.title,
                    last_updated=p.last_updated,
                    items=[] if p.blocked_secret else extract_pending_items(p.pending_body),
                    section_found=p.pending_found,
                    blocked_secret=p.blocked_secret,
                )
            )
        blocks.append(_format_pending_digest(projects))
        pending_files = [p.rel_path for p in projects if not p.blocked_secret]

    if not blocks and not warnings:
        return MemoryContext()

    # 3. Enforce explicit total character cap with visible warning (never silent truncation)
    actual_total_chars = sum(len(b) for b in blocks) + max(0, 2 * (len(blocks) - 1))
    assembled_blocks: list[str] = []
    used = 0
    total_truncated = False
    omitted_blocks = 0
    for idx, blk in enumerate(blocks):
        sep_len = 2 if assembled_blocks else 0
        if used + sep_len + len(blk) <= max_total_chars:
            assembled_blocks.append(blk)
            used += sep_len + len(blk)
        else:
            remaining = max_total_chars - used - sep_len
            if remaining >= 200:
                assembled_blocks.append(blk[:remaining].rstrip() + "\n⚠️ [تم القص عند الحد الإجمالي]")
                used += sep_len + remaining
                omitted_blocks = len(blocks) - idx - 1
            else:
                omitted_blocks = len(blocks) - idx
                assembled_blocks.append(f"⚠️ [تم القص عند الحد الإجمالي: تم استبعاد {omitted_blocks} قسم/ملف]")
            total_truncated = True
            break

    if total_truncated:
        extra_note = f" (واستبعاد {omitted_blocks} قسم/ملف)" if omitted_blocks > 0 else ""
        w = (
            f"⚠️ تنبيه حجم إجمالي: تجاوزت ملفات الذاكرة الحد الإجمالي المسموح "
            f"({actual_total_chars} > {max_total_chars} حرف) "
            f"فتم قصّ جزء من المحتوى{extra_note} — لا تعتمد على الأجزاء المقصوصة بصمت."
        )
        warnings.append(w)
        log.warning(
            "persistent memory exceeded max_total_chars (%d > %d)",
            actual_total_chars,
            max_total_chars,
        )

    parts = [MEMORY_RULES_PROMPT, "=== محتوى الذاكرة الدائمة ===", "\n\n".join(assembled_blocks)]
    if warnings:
        parts.append("=== تنبيهات الذاكرة ===\n" + "\n".join(warnings))

    return MemoryContext(
        prompt="\n\n".join(parts),
        loaded_files=loaded_files,
        pending_files=pending_files,
        pending_groups=pending_groups,
        warnings=warnings,
        is_pending_query=pending_q,
        is_pure_pending_query=pure_pending_q,
        blocked_files=blocked_files,
        truncated_files=truncated_files,
        total_truncated=total_truncated,
        total_chars=actual_total_chars,
    )


# ------------------------------------------------------------------ Conflict detection & reporting

_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩٪", "0123456789%")
_TIME_TOKEN_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")

_METRIC_SPECS: tuple[tuple[str, str, bool, tuple[re.Pattern[str], ...]], ...] = (
    (
        "sent",
        "انبعت",
        False,
        (
            re.compile(r"(?:انبعت|المرسل|المُرسل|المرسلة|أرسل|أُرسل|ارسل|\bsent\b|\bsubmitted\b)\s*[:：=]?\s*(\d+(?:\.\d+)?)", re.I),
            re.compile(r"(\d+)\s*(?:سؤال|أسئلة|إجابة|إجابات|اجابة|اجابات)?\s*(?:انبعت|مرسل|مرسلة|مُرسلة|\bsent\b|\bsubmitted\b)", re.I),
        ),
    ),
    (
        "resolved",
        "انحسم",
        False,
        (
            re.compile(r"(?:انحسم|حُسم|حسم|انحلّ|انحل|انحلّت|انحلت|محسوم|محسومة|محلول|محلولة|\bresolved\b)\s*[:：=]?\s*(\d+(?:\.\d+)?)", re.I),
            re.compile(r"(\d+)\s*(?:إجابة|إجابات|اجابة|اجابات|سؤال|أسئلة)?\s*(?:انحسم|حُسم|محسوم|محسومة|محلول|محلولة|\bresolved\b)", re.I),
        ),
    ),
    (
        "coverage",
        "التغطية",
        True,
        (
            # «تغطيتك 46.2%» (possessive) counts as coverage, same as «التغطية: 45%».
            # The taa marbuta (ة) becomes taa (ت) before the suffix: تغطية -> تغطيتك.
            re.compile(r"(?:(?:التغطية|تغطية|التغطيه|تغطيه)|(?:تغطيت|تغطيته|تغطيتك)(?:ك|كم|كما|كن|ه|ها|هم|هن))\s*[:：=]?\s*(\d+(?:\.\d+)?)\s*%?", re.I),
            re.compile(r"\bcoverage\b\s*[:：=]?\s*(\d+(?:\.\d+)?)\s*%?", re.I),
        ),
    ),
    (
        "accuracy",
        "الدقة",
        True,
        (
            re.compile(r"(?:(?:الدقة|دقة|الدقه|دقه)|(?:دقت|دقته|دقتك)(?:ك|كم|كما|كن|ه|ها|هم|هن))\s*[:：=]?\s*(\d+(?:\.\d+)?)\s*%?", re.I),
            re.compile(r"\baccuracy\b\s*[:：=]?\s*(\d+(?:\.\d+)?)\s*%?", re.I),
        ),
    ),
    (
        "confidence",
        "متوسط الثقة",
        True,
        (
            re.compile(r"(?:متوسط\s+(?:الثقة|ثقة|ثقتك|ثقتكم|ثقته|ثقتها)|الثقة\s+المعلنة|\bmean\s+confidence\b|\bavg\.?\s+confidence\b|\baverage\s+confidence\b)\s*[:：=]?\s*(\d+(?:\.\d+)?)\s*%?", re.I),
            # Possessive «ثقتك 68%» is a measured figure. A bare «ثقة 90%» is not: a rule such as
            # «لا تعطي ثقة 90% إلا بدليل قوي» is an instruction, not a measured mean confidence.
            re.compile(r"(?:^|[\s،,;|])(?:ثقتك|ثقتكم|ثقته|ثقتها)\s*[:：=]?\s*(\d+(?:\.\d+)?)\s*%", re.I),
            re.compile(r"(?:^|[\s،,;|])(?:الثقة|ثقة)\s*[:：=]\s*(\d+(?:\.\d+)?)\s*%", re.I),
            re.compile(r"\bconfidence\b\s*[:：=]?\s*(\d+(?:\.\d+)?)\s*%", re.I),
        ),
    ),
    (
        "brier",
        "Brier",
        False,
        (
            re.compile(r"\bbrier(?:\s+score)?\s*[:：=]?\s*(\d+(?:\.\d+)?)", re.I),
        ),
    ),
    (
        "ece",
        "ECE",
        False,
        (
            re.compile(r"(?:خطأ\s+المعايرة(?:\s*\(?ece\)?)?|\bece\b)\s*[:：=]?\s*(\d+(?:\.\d+)?)", re.I),
        ),
    ),
    (
        "answered",
        "المُجاب",
        False,
        (
            re.compile(r"(?:جاوبت|أجاب|مُجاب|مجاب|\banswered\b)\s*[:：=]?\s*(\d+(?:\.\d+)?)", re.I),
        ),
    ),
    (
        "idk",
        "ما بعرف",
        False,
        (
            re.compile(r"(?:«?ما\s+بعرف»?|\bidk\b|\babstain(?:ed)?\b)\s*(?:على)?\s*[:：=]?\s*(\d+(?:\.\d+)?)", re.I),
        ),
    ),
    (
        "high_conf_wrong",
        "أخطاء بثقة عالية",
        False,
        (
            re.compile(r"(?:أخطاء\s+بثقة\s+عالية|غلط(?:ات)?\s+بثقة\s+عالية|\bhigh[- ]conf(?:idence)?\s+(?:wrong|errors?)\b)\s*[:：=]?\s*(\d+(?:\.\d+)?)", re.I),
        ),
    ),
)

_METRIC_LABELS: dict[str, str] = {key: label for key, label, _, _ in _METRIC_SPECS}
_METRIC_ORDER: tuple[str, ...] = tuple(key for key, _, _, _ in _METRIC_SPECS)


def extract_named_metrics(text: str) -> dict[str, str]:
    """Extract named quantitative metrics (sent, resolved, coverage, accuracy, confidence, Brier, ECE, ...).

    Ignores dates, clock timestamps (e.g. 17:20), and unlabeled raw numbers so conflict comparisons
    never pair unrelated values.
    """
    cleaned = (text or "").translate(_AR_DIGITS)
    cleaned = _DATE_TOKEN_RE.sub(" ", cleaned)
    cleaned = _TIME_TOKEN_RE.sub(" ", cleaned)
    out: dict[str, str] = {}
    for key, _label, is_pct, patterns in _METRIC_SPECS:
        for pat in patterns:
            m = pat.search(cleaned)
            if not m:
                continue
            raw_num = m.group(1)
            try:
                float(raw_num)
            except ValueError:
                continue
            out[key] = f"{raw_num}%" if is_pct else raw_num
            break
    return out


_OLDER_HEADING_RE = re.compile(r"^#+\s*.*أرقام أقدم.*$", re.M)
_LIVE_CHECK_HEADING_RE = re.compile(r"^#+\s*.*فحص حي.*$", re.M)
_HEADING_RE = re.compile(r"^#+\s", re.M)


def latest_figures_text(body: str) -> str:
    """The part of one memory file that holds its LATEST figures.

    A project file can carry an earlier daily report and a later live check of the same day (qants-mizan.md,
    27/12/2026: report «انحسم 45، تغطية 40%», later live check «انحسم 50، تغطية 36%»), then an «أرقام أقدم»
    section kept for comparison only. When a «فحص حي» section exists before «أرقام أقدم», that section (up to the
    next heading) is the latest; otherwise the file up to «أرقام أقدم». Files without these headings are unchanged.
    """
    text = body or ""
    older = _OLDER_HEADING_RE.search(text)
    head = text[: older.start()] if older else text
    live = list(_LIVE_CHECK_HEADING_RE.finditer(head))
    if not live:
        return head if older else text
    start = live[-1].start()
    nxt = _HEADING_RE.search(head, live[-1].end())
    return head[start: nxt.start()] if nxt else head[start:]


def _metric_float(val: str) -> float:
    return float((val or "0").rstrip("%"))


# Whole words only: «منشوره» / «مقبوله» (forms such as «مش منشوره» or «أرقام منشوره») are not a
# published/accepted status, and «open» inside «open-meteo» is a product name, not the status «open».
_AR_LETTER = r"\u0621-\u064a"
_STATUS_DONE_RE = re.compile(
    rf"(?<![{_AR_LETTER}])(?:مدموج|مغلق|مقبول|منشور)(?![{_AR_LETTER}])"
    r"|(?<![\w-])(?:merged|deployed)(?![\w-])"
)
_STATUS_OPEN_RE = re.compile(
    rf"(?<![{_AR_LETTER}])(?:غير مدموج|مفتوح|معلق|معلّق)(?![{_AR_LETTER}])"
    r"|(?<![\w-])(?:open|unmerged|pending)(?![\w-])"
)
_STATUS_ON_RE = re.compile(
    rf"(?<![{_AR_LETTER}])(?:شغال|شغّال|مفعل|مفعّل|نشط)(?![{_AR_LETTER}])"
    r"|(?<![\w-])(?:enabled|active)(?![\w-])"
)
_STATUS_OFF_RE = re.compile(
    rf"(?<![{_AR_LETTER}])(?:مطفي|موقوف|متوقف|معطل|معطّل)(?![{_AR_LETTER}])"
    r"|(?<![\w-])(?:disabled|standby|off)(?![\w-])"
)


def _status_polarity(text: str) -> set[str]:
    norm = normalize_text(text)
    pol: set[str] = set()
    if _STATUS_DONE_RE.search(norm):
        pol.add("done")
    if _STATUS_OPEN_RE.search(norm):
        pol.add("open")
    if _STATUS_ON_RE.search(norm):
        pol.add("on")
    if _STATUS_OFF_RE.search(norm):
        pol.add("off")
    return pol


def detect_memory_conflicts(memory_context: str, hits: list) -> list[str]:
    """Detect concrete conflicts between persistent project memory blocks and library hits.

    Compares ONLY matched named metrics (e.g. sent vs sent, resolved vs resolved, coverage vs coverage)
    and returns concise Arabic conflict descriptions naming both sources and dates.
    """
    if not memory_context or not hits:
        return []
    mem_blocks = _MEM_BLOCK_RE.findall(memory_context)
    if not mem_blocks:
        return []

    conflicts: list[str] = []
    seen_pairs: set[tuple[str, str]] = set()

    for rel_path, mem_date, mem_body in mem_blocks:
        rel_path = rel_path.strip()
        if rel_path.endswith("owner.md"):
            continue
        mem_date = mem_date.strip()
        mem_tokens = _tokens(rel_path + " " + mem_body)
        mem_metrics = extract_named_metrics(latest_figures_text(mem_body))
        mem_dates = set(_DATE_TOKEN_RE.findall(mem_date + " " + mem_body))
        mem_pol = _status_polarity(mem_body)

        for h in hits:
            hit_title = str(getattr(h, "title", "") or getattr(h, "book_id", "")).strip()
            hit_text = str(getattr(h, "text", "") or "").strip()
            hit_loc = str(getattr(h, "locator", "") or "").strip()
            pair = (rel_path, hit_title)
            if pair in seen_pairs:
                continue

            hit_tokens = _tokens(hit_title + " " + hit_text)
            overlap = mem_tokens & hit_tokens
            has_topic_overlap = len(overlap) >= 2 or bool(overlap & _STRONG_DOMAIN_TOKENS)
            if not has_topic_overlap:
                continue

            hit_metrics = extract_named_metrics(hit_text)
            hit_dates = _DATE_TOKEN_RE.findall(hit_title + " " + hit_text)
            hit_date = hit_dates[0] if hit_dates else None
            hit_pol = _status_polarity(hit_text)

            matched_diff_keys = [
                k for k in _METRIC_ORDER
                if k in mem_metrics and k in hit_metrics
                and abs(_metric_float(mem_metrics[k]) - _metric_float(hit_metrics[k])) > 1e-6
            ]

            src_label = f"«{hit_title}»" + (f" ({hit_loc})" if hit_loc else "")
            hit_date_part = f"، بتاريخ {hit_date}" if (hit_date and hit_date not in hit_title) else ""

            reasons: list[str] = []
            if matched_diff_keys:
                mem_summary = "، ".join(f"{_METRIC_LABELS[k]} {mem_metrics[k]}" for k in matched_diff_keys)
                hit_summary = "، ".join(f"{_METRIC_LABELS[k]} {hit_metrics[k]}" for k in matched_diff_keys)
                reasons.append(
                    f"اختلاف أرقام — الذاكرة ({rel_path}، بتاريخ {mem_date}): {mem_summary} "
                    f"مقابل المكتبة ({src_label}{hit_date_part}): {hit_summary}"
                )
            if (("done" in mem_pol and "open" in hit_pol) or ("open" in mem_pol and "done" in hit_pol)
                    or ("on" in mem_pol and "off" in hit_pol) or ("off" in mem_pol and "on" in hit_pol)):
                reasons.append(
                    f"اختلاف في الحالة بين الذاكرة ({rel_path}، بتاريخ {mem_date}) "
                    f"والمكتبة ({src_label}{hit_date_part}) (مدموج/مفتوح أو شغّال/مطفي)"
                )
            if not reasons and mem_dates and hit_dates and not (mem_dates & set(hit_dates)) and (mem_metrics or hit_metrics):
                reasons.append(
                    f"تواريخ مختلفة بين الذاكرة ({rel_path}، بتاريخ {mem_date}) "
                    f"والمكتبة ({src_label}{hit_date_part})"
                )

            if reasons:
                seen_pairs.add(pair)
                conflicts.append("؛ ".join(reasons))
    return conflicts


NO_LIVE_SOURCE_NOTE_AR = "لم يُفحص مصدر حي في هذا الرد، فتُرجّح الذاكرة الأحدث على درس المكتبة"

# Exact comparison form the answer must carry: الذاكرة (<path>، بتاريخ <date>): ... مقابل المكتبة (<source>): ...
_EXACT_COMPARISON_RE = re.compile(
    r"الذاكرة\s*\([^()]*،\s*بتاريخ[^()]*\)\s*:[^\n]*?مقابل\s+المكتبة\s*\("
)
_COMPARISON_CLAUSE_RE = re.compile(r"(الذاكرة\s*\(.*مقابل\s+المكتبة\s*\(.*)$", re.S)

# A negation right before «المصدر الحي» / «الأرقام الحية» makes the phrase honest (e.g. «لم يُفحص مصدر حي»).
_NEGATION_BEFORE_RE = re.compile(
    r"(?:لم|لن|لا|ليس|ليست|بدون|دون|بلا|ما|غير|ولا|not|no)\s+(?:\S+\s+){0,2}$",
    re.I,
)
_FALSE_LIVE_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"المصدر\s+الحي(?:ّ|ة)?"), "ملف الذاكرة"),
    (re.compile(r"(?:ال)?[أا]رقام\s+(?:ال)?حي(?:ّة|ة)"), "أرقام ملف الذاكرة"),
    (re.compile(r"\blive\s+(?:source|figures|numbers|data)\b", re.I), "memory file"),
    # 28 Dec 2026 (live bug): «مع فحص حي لجواز ميزان الساعة 23:16» copied from the memory file into a reply that also
    # says «لم يُفحص مصدر حي». A check recorded in memory is not a live check made in this reply.
    (re.compile(r"فحص(?:ت)?\s+حي(?:ّ)?(?![\u0600-\u06ff])"), "فحص مسجّل بالذاكرة"),
    (re.compile(r"\b(?:a\s+)?live\s+check\b", re.I), "a check recorded in memory"),
]


def sanitize_false_live_source_claims(answer: str) -> str:
    """Rewrite claims that call memory-file figures «المصدر الحي» / «الأرقام الحية» when no live source was checked.

    Phrases preceded by a negation (e.g. «لم يُفحص مصدر حي») are left untouched.
    """
    if not answer:
        return answer
    out = answer
    for pat, repl in _FALSE_LIVE_PATTERNS:
        pieces: list[str] = []
        pos = 0
        for m in pat.finditer(out):
            before = out[max(0, m.start() - 40):m.start()]
            pieces.append(out[pos:m.start()])
            pieces.append(m.group(0) if _NEGATION_BEFORE_RE.search(before) else repl)
            pos = m.end()
        pieces.append(out[pos:])
        out = "".join(pieces)
    return out


def has_false_live_source_claim(answer: str) -> bool:
    """True if the answer still labels something «المصدر الحي» / «الأرقام الحية» without a negation."""
    return sanitize_false_live_source_claims(answer) != answer


def conflict_comparison_line(conflicts: list[str], lang: str = "ar") -> str:
    """Deterministic structured comparison line built from the detected conflict descriptions."""
    clauses: list[str] = []
    for c in conflicts:
        m = _COMPARISON_CLAUSE_RE.search(c)
        clauses.append((m.group(1) if m else c).strip().rstrip("."))
    body = "؛ ".join(dict.fromkeys(clauses))
    if lang == "ar":
        return (
            f"تعارض غير محسوم من مصدر حي: {body}. "
            "لم يُفحص مصدر حي، فتم ترجيح ملف الذاكرة الأحدث على درس المكتبة."
        )
    return (
        f"Conflict not resolved by a live source: {body}. "
        "No live source was checked, so the newer memory file takes precedence over the library lesson."
    )


def format_conflict_prompt(conflicts: list[str]) -> str:
    """Build a mandatory prompt block requiring explicit matched-metric conflict disclosure."""
    if not conflicts:
        return ""
    lines = [
        "=== ⚠️ تنبيه تعارض بين الذاكرة الدائمة والمكتبة (إلزامي ذكره) ===",
        "تم رصد تعارض بين ملف الذاكرة الدائمة ومصادر المكتبة:",
    ]
    for c in conflicts:
        lines.append(f"- {c}")
    lines.append(
        "تنبيه مهم: لم يُجلب ولم يُفحص أي مصدر حي في هذا الرد. أرقام ملف الذاكرة هي أرقام ملف الذاكرة فقط، "
        "وممنوع تسميتها «المصدر الحي» أو «الأرقام الحية» أو القول إن مصدراً حياً أكدها."
    )
    lines.append(
        "قاعدة إلزامية: اذكر التعارض صراحةً بمقارنة نفس المؤشرات فقط بهذه الصيغة حرفياً: "
        "«الذاكرة (<path>، بتاريخ <date>): <matched metrics> مقابل المكتبة (<source>): <matched metrics>»، "
        f"ثم اكتب: «{NO_LIVE_SOURCE_NOTE_AR}». "
        "أولوية المصادر تبقى: المصدر الحي أولاً (فقط إن فُحص فعلاً في هذا الرد) > ملف الذاكرة الأحدث تاريخاً > درس المكتبة آخراً. "
        "ولا تخلط بين مؤشرات غير متقابلة أو أرقام ساعات، ولا تختر نسخة واحدة بصمت."
    )
    return "\n".join(lines)



def _has_deterministic_conflict_line(text: str) -> bool:
    return any(
        ln.strip().startswith(("تعارض غير محسوم من مصدر حي", "Conflict not resolved by a live source"))
        for ln in (text or "").splitlines()
    )


def _comparison_sides(line: str) -> tuple[str, str] | None:
    """Split an exact-form comparison into (memory-side metrics, library-side metrics)."""
    m = re.search(r"الذاكرة\s*\([^()]*،\s*بتاريخ[^()]*\)\s*:(.*?)مقابل\s+المكتبة\s*\(", line)
    if not m:
        return None
    mem_side = m.group(1)
    rest = line[m.end():]
    depth = 1
    idx = 0
    while idx < len(rest) and depth:
        if rest[idx] == "(":
            depth += 1
        elif rest[idx] == ")":
            depth -= 1
        idx += 1
    lib_side = rest[idx:]
    if ":" in lib_side:
        lib_side = lib_side.split(":", 1)[1]
    return mem_side, lib_side


def _required_metric_keys(conflicts: list[str]) -> tuple[set[str], set[str]]:
    mem_keys: set[str] = set()
    lib_keys: set[str] = set()
    for c in conflicts:
        sides = _comparison_sides(c)
        if not sides:
            continue
        mem_keys |= set(extract_named_metrics(sides[0]))
        lib_keys |= set(extract_named_metrics(sides[1]))
    return mem_keys, lib_keys


def _line_omits_matched_metric(line: str, mem_keys: set[str], lib_keys: set[str]) -> bool:
    sides = _comparison_sides(line)
    if sides is None:
        return False
    have_mem = set(extract_named_metrics(sides[0]))
    have_lib = set(extract_named_metrics(sides[1]))
    return bool((mem_keys - have_mem) or (lib_keys - have_lib))


def _replace_incomplete_comparison_lines(answer: str, conflicts: list[str], lang: str) -> str:
    """Replace an exact-form comparison line that omits a matched metric with the complete deterministic line.

    Live Test 2 after PR #45: the model wrote «الذاكرة (...، بتاريخ ...): انبعت 55، انحسم 40 مقابل المكتبة (...):
    انبعت 50، انحسم 39», which matches the exact form but drops التغطية 45% vs 46.2%. Because the form matched,
    the complete deterministic line was never added. Replace such a line in place; never leave two comparison lines.
    """
    mem_keys, lib_keys = _required_metric_keys(conflicts)
    if not mem_keys and not lib_keys:
        return answer
    deterministic = conflict_comparison_line(conflicts, lang)
    lines = answer.splitlines()
    complete_present = deterministic in answer or any(
        _EXACT_COMPARISON_RE.search(ln) and not _line_omits_matched_metric(ln, mem_keys, lib_keys)
        for ln in lines
    )
    out: list[str] = []
    inserted = False
    for ln in lines:
        if _EXACT_COMPARISON_RE.search(ln) and _line_omits_matched_metric(ln, mem_keys, lib_keys):
            if complete_present or inserted:
                continue  # a complete comparison is already kept: drop the incomplete duplicate
            out.append(deterministic)
            inserted = True
            continue
        out.append(ln)
    return "\n".join(out)


def ensure_conflict_mentioned(answer: str, conflicts: list[str], lang: str = "ar",
                             live_source_checked: bool = False) -> str:
    """Guarantee explicit, honest conflict disclosure in the final answer.

    When conflicts exist and no live source was checked this turn:
    - rewrite any false claim calling memory figures «المصدر الحي» / «الأرقام الحية»;
    - append the exact structured comparison line unless the answer already carries the exact
      «الذاكرة (...، بتاريخ ...): ... مقابل المكتبة (...)» form.
    """
    if not conflicts or not answer:
        return answer
    if live_source_checked:
        if _CONFLICT_ACK_RE.search(answer):
            return answer
        summary = conflicts[0]
        if lang == "ar":
            note = (
                f"ملاحظة تعارض: {summary}. "
                "حسب أولوية المصادر (المصدر الحي > ملف الذاكرة الأحدث > درس المكتبة)، تم ترجيح المصدر الحي."
            )
        else:
            note = (
                f"Conflict note: {summary}. "
                "Per precedence (live source > newest memory file > library lesson), the live source takes precedence."
            )
        return f"{answer.rstrip()}\n{note}"

    out = sanitize_false_live_source_claims(answer)
    if _EXACT_COMPARISON_RE.search(out):
        out = _replace_incomplete_comparison_lines(out, conflicts, lang)
        if _EXACT_COMPARISON_RE.search(out) or _has_deterministic_conflict_line(out):
            if lang == "ar" and "لم يُفحص مصدر حي" not in out and "لم يفحص مصدر حي" not in out:
                out = f"{out.rstrip()}\n{NO_LIVE_SOURCE_NOTE_AR}."
            return out
    return f"{out.rstrip()}\n{conflict_comparison_line(conflicts, lang)}"

_USER_CONFLICT_NOTE_AR = "⚠️ تنبيه: في تعارض بملاحظاتي وممكن تكون المعلومة قديمة، ولم يُفحص مصدر حي في هذا الرد."
_USER_CONFLICT_NOTE_EN = "⚠️ Note: some of my saved notes conflict or may be outdated, and no live source was checked in this reply."
_VERBOSE_CONFLICT_LINE_RE = re.compile(
    r"^(?:تعارض غير محسوم من مصدر حي|Conflict not resolved by a live source|ملاحظة تعارض:|Conflict note:)"
)


def clean_user_conflict_notes(text: str, lang: str = "ar") -> str:
    """Replace verbose technical conflict paragraphs (file paths / internal lesson titles) with one short
    plain Arabic/English line for the user, sending full details to the application log only."""
    if not text:
        return text
    lines = text.splitlines()
    out: list[str] = []
    found_details: list[str] = []
    for ln in lines:
        s = ln.strip()
        if _VERBOSE_CONFLICT_LINE_RE.match(s) or _EXACT_COMPARISON_RE.search(s):
            found_details.append(s)
            continue
        if found_details and s.startswith(("لم يُفحص مصدر حي في هذا الرد", "لم يفحص مصدر حي في هذا الرد")):
            found_details.append(s)
            continue
        out.append(ln)
    if not found_details:
        return text
    log.info("unresolved_conflict_details: %s", " | ".join(found_details))
    short = _USER_CONFLICT_NOTE_AR if lang == "ar" else _USER_CONFLICT_NOTE_EN
    body = "\n".join(out).strip()
    if not body:
        return short
    from .answer_rules import insert_before_conf
    return insert_before_conf(body, short)

