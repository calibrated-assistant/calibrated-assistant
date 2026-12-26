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

from . import policy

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
    "4. الأمان: لا تُحفظ ولا تُذكر أي كلمات سر أو رموز تحقق أو توكنات أو بيانات بطاقات أبداً."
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
class MemoryContext:
    prompt: str = ""
    loaded_files: list[str] = field(default_factory=list)
    pending_files: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    is_pending_query: bool = False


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
    """Return labels of any secret/credential patterns found via policy.py."""
    kind = policy.secret_kind(text)
    return [kind] if kind else []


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


def is_pending_approval_query(question: str) -> bool:
    """Return True when the user asks what is waiting for Allan's approval/decision."""
    return bool(_PENDING_QUERY_RE.search(normalize_text(question)))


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
    return "\n".join(lines)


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
    blocks: list[str] = []

    # 1. Always read memory/owner.md if present
    owner_candidate = mem_dir / "owner.md"
    if owner_candidate.exists() or owner_candidate.is_symlink():
        try:
            owner_mf, ws = load_memory_file(mem_dir, "owner.md", max_file_chars=max_file_chars)
            warnings.extend(ws)
            if owner_mf is not None:
                blocks.append(_format_file_block(owner_mf))
                if not owner_mf.blocked_secret:
                    loaded_files.append(owner_mf.rel_path)
        except MemoryPathError as e:
            w = f"⚠️ تم رفض memory/owner.md لأنه خارج نطاق memory/: {e}"
            warnings.append(w)
            log.warning("rejected owner.md: %s", e)

    # 2. Load relevant memory/projects/*.md (and/or pending-approval sections)
    projects, proj_warnings = list_project_files(mem_dir, max_file_chars=max_file_chars)
    warnings.extend(proj_warnings)

    pending_q = is_pending_approval_query(question)
    relevant_projects, sel_warnings = select_project_files(question, projects, max_files=max_project_files)
    warnings.extend(sel_warnings)

    seen_warn_paths: set[str] = set()
    for proj in relevant_projects:
        blocks.append(_format_file_block(proj))
        warnings.extend(proj.file_warnings)
        seen_warn_paths.add(proj.rel_path)
        if not proj.blocked_secret:
            loaded_files.append(proj.rel_path)

    if pending_q:
        for p in projects:
            if p.rel_path not in seen_warn_paths:
                warnings.extend(p.file_warnings)
        blocks.append(_format_pending_digest(projects))
        pending_files = [p.rel_path for p in projects if not p.blocked_secret]

    if not blocks and not warnings:
        return MemoryContext()

    # 3. Enforce explicit total character cap with visible warning (never silent truncation)
    assembled_blocks: list[str] = []
    used = 0
    total_truncated = False
    for blk in blocks:
        sep_len = 2 if assembled_blocks else 0
        if used + sep_len + len(blk) <= max_total_chars:
            assembled_blocks.append(blk)
            used += sep_len + len(blk)
        else:
            remaining = max_total_chars - used - sep_len
            if remaining >= 200:
                assembled_blocks.append(blk[:remaining].rstrip())
                used += sep_len + remaining
            total_truncated = True
            break

    if total_truncated:
        w = (
            f"⚠️ تنبيه حجم إجمالي: تجاوزت ملفات الذاكرة الحد الإجمالي المسموح ({max_total_chars} حرف) "
            "فتم قصّ/استبعاد جزء من المحتوى — لا تعتمد على الأجزاء المقصوصة بصمت."
        )
        warnings.append(w)
        log.warning("persistent memory exceeded max_total_chars (%d)", max_total_chars)

    parts = [MEMORY_RULES_PROMPT, "=== محتوى الذاكرة الدائمة ===", "\n\n".join(assembled_blocks)]
    if warnings:
        parts.append("=== تنبيهات الذاكرة ===\n" + "\n".join(warnings))

    return MemoryContext(
        prompt="\n\n".join(parts),
        loaded_files=loaded_files,
        pending_files=pending_files,
        warnings=warnings,
        is_pending_query=pending_q,
    )
