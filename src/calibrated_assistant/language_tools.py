"""Language tools (toolkit batch 1, Allan's request 28 Dec 2026): translation, writing, proofreading, simplifying,
explaining a term, summaries and meeting minutes.

Why this module exists: the chat path forces every reply into short Levantine Arabic (SIMPLE_SYSTEM, enforce_arabic),
so «ترجم هالنص للإنجليزي» was refused or translated back to Arabic. A language task is detected here with keyword
rules (no model call), runs with its own prompt, and skips the Arabic-only rewrite.

Deterministic guards, no model call:
* every number in the source must appear in the output (Arabic-Indic digits, thousands separators and leading zeros
  are normalised first), and no new number may appear in a draft, a summary or a proofread text;
* every Latin name/acronym in an Arabic source stays exactly as written; a glossary name (علان عبيد = Allan Obaid)
  must come out in its glossary form;
* a failed check gets ONE repair call with the problems listed; what still fails is shown to Allan, never hidden.

Standard library only (the model is passed in). Nothing here sends, publishes, deletes or spends.
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------- kinds

TRANSLATE, PROOFREAD, DRAFT, SIMPLIFY, EXPLAIN, SUMMARY, MEETING = (
    "translate", "proofread", "draft", "simplify", "explain", "summary", "meeting")
KINDS = (TRANSLATE, PROOFREAD, DRAFT, SIMPLIFY, EXPLAIN, SUMMARY, MEETING)

CHUNK_CHARS = 2500            # one model call per chunk; paragraphs are never split mid-sentence when avoidable
MAX_TASK_CHARS = 60_000       # longer pasted texts are refused with a clear line, never cut silently

# Built-in names whose spelling Allan fixed (profile: Allan Obaid / علان عبيد). Extra pairs: glossary.json in the data
# dir, {"علان عبيد": "Allan Obaid", ...}. Longest key first, so «علان عبيد» wins over «علان».
DEFAULT_GLOSSARY: dict[str, str] = {
    "علان عبيد": "Allan Obaid",
    "علان": "Allan",
    "عثمان": "Othman",
    "ديوان الميزان": "Diwan al-Mizan",
    "ميزان": "Mizan",
}

_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫٬−", "01234567890123456789.,-")
_TASHKEEL = re.compile(r"[\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06ed\u0640]")


def _norm_ar(text: str) -> str:
    s = unicodedata.normalize("NFKC", text or "")
    s = _TASHKEEL.sub("", s)
    s = s.translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي"}))
    return re.sub(r"\s+", " ", s).strip().casefold()


def has_arabic(text: str) -> bool:
    return any("\u0600" <= c <= "\u06ff" for c in text or "")


def text_lang(text: str) -> str:
    ar = sum(1 for c in text or "" if "\u0600" <= c <= "\u06ff")
    la = sum(1 for c in text or "" if c.isascii() and c.isalpha())
    return "ar" if ar >= la else "en"


# ---------------------------------------------------------------- detection

@dataclass
class LangTask:
    kind: str
    payload: str              # the text to work on (or the term, or the draft brief)
    target: str = ""          # translate: "en" | "ar"
    instruction: str = ""     # the request line itself (tone, audience, format)
    reply_lang: str = "ar"


_V = r"(?:^|[\s«\"'(،,.:؛!؟?])"
_TRANSLATE = re.compile(
    _V + r"(?:ترجم|ترجملي|ترجمي|ترجمها|ترجمه|ترجمو|ترجمة|ترجمه)|\btranslat(?:e|ion)\b", re.I)
_TO_EN = re.compile(r"(?:لل|ل|الى ال|إلى ال|على ال)?(?:انجليزي|إنجليزي|انكليزي|إنكليزي|انجليزيه|الانجليزيه|انقليزي)|"
                    r"\b(?:to|into|in) english\b|\benglish\b", re.I)
_TO_AR = re.compile(r"(?:لل|ل|الى ال|إلى ال|على ال)?(?:عربي|عربيه|العربيه)\b|\b(?:to|into|in) arabic\b|\barabic\b", re.I)
_PROOFREAD = re.compile(_V + r"(?:دقق|دققلي|دقّق|صحح(?:لي)? (?:لغويا|لغوياً|الاخطاء|الأخطاء|الاملاء|الإملاء|النص|هالنص)|"
                        r"تدقيق لغوي|صحح (?:لغة|القواعد))|\bproof-?read\b|\bfix (?:the )?(?:grammar|typos|spelling)\b",
                        re.I)
_SIMPLIFY = re.compile(_V + r"(?:بسط|بسّط|بسطلي|بسّطلي|سهل(?:لي)? (?:النص|هالنص|الكلام)|اعد صياغته? ببساطه)|"
                       r"\bsimplify\b|\bplain (?:english|words)\b", re.I)
_EXPLAIN = re.compile(r"(?:اشرح(?:لي)?|فسر(?:لي)?|فسّر(?:لي)?)\s+(?:مصطلح|كلمة|كلمه|معنى)\s*|"
                      r"(?:شو|ما|ايش)\s+(?:يعني|معنى|معناه?)\s+(?=[\"«']?[A-Za-z])|"
                      r"\bexplain (?:the )?term\b|\bwhat does\b.+\bmean\b", re.I)
_MEETING = re.compile(r"(?:لخص|لخّص|تلخيص|ملخص|محضر)\s*(?:لي\s*)?(?:هال|ال)?(?:اجتماع|ميتنغ|ميتينغ|مكالمه|مكالمة|نقاش)|"
                      r"\bmeeting (?:minutes|summary|notes)\b|\bsummari[sz]e (?:the |this )?(?:meeting|call)\b|"
                      r"\b(?:decisions|action items) from\b", re.I)
_SUMMARY = re.compile(_V + r"(?:لخص|لخّص|لخصلي|لخّصلي|تلخيص|اعمل(?:لي)? ملخص)|\bsummari[sz]e\b|\btl;?dr\b", re.I)
_DRAFT = re.compile(
    r"(?:اكتب(?:لي)?|صيغ(?:لي)?|صيّغ(?:لي)?|اصيغ|جهز(?:لي)?|جهّز(?:لي)?|حضر(?:لي)?|حضّر(?:لي)?|نسق(?:لي)?|اعمل(?:لي)?)\s+"
    r"(?:(?:\S+\s+){0,2})?(?:رساله|رسالة|رد|ردا|رداً|منشور|بوست|تغريده|تغريدة|تقرير|ايميل|إيميل|بريد|خطاب|اعلان|إعلان)|"
    r"\b(?:write|draft|compose)\b.{0,40}\b(?:email|message|reply|post|tweet|report|letter|announcement)\b",
    re.I | re.S)
# a request to send / publish is not a writing task (and is gated): never caught as a draft
_SEND = re.compile(r"(?:ابعث|ابعت|ارسل|أرسل|انشر|إنشر|بعتها|انشرها)\b|\b(?:send|publish|post it|tweet it)\b", re.I)


def _payload(text: str, head: re.Match | None) -> tuple[str, str]:
    """(instruction, payload): text in quotes, after the first colon/newline, or after the trigger word."""
    t = (text or "").strip()
    for a, b in (("«", "»"), ("\"", "\""), ("“", "”"), ("```", "```")):
        i = t.find(a)
        j = t.rfind(b)
        if i != -1 and j > i + len(a):
            inner = t[i + len(a):j].strip()
            if len(inner) >= 2:
                return (t[:i] + t[j + len(b):]).strip(), inner
    m = re.search(r"[:：\n]", t)
    if m and len(t[m.end():].strip()) >= 2:
        return t[:m.start()].strip(), t[m.end():].strip()
    if head is not None:
        return t[:head.end()].strip(), t[head.end():].strip(" :،,")
    return t, ""


def detect(text: str) -> LangTask | None:
    """A language task, or None for a normal chat turn. Keyword rules only; conservative on purpose."""
    t = (text or "").strip()
    if not t or t.startswith("/"):
        return None
    first = t.split("\n", 1)[0][:300]          # the trigger must be in the request line, not inside the pasted text
    norm = _norm_ar(first)
    rl = text_lang(first)
    m = _TRANSLATE.search(norm)
    if m:
        instr, body = _payload(t, _TRANSLATE.search(t))
        if not body:
            return None
        head = _norm_ar(instr or first)
        if _TO_EN.search(head):
            target = "en"
        elif _TO_AR.search(head):
            target = "ar"
        else:
            target = "en" if text_lang(body) == "ar" else "ar"
        return LangTask(TRANSLATE, body, target=target, instruction=instr,
                        reply_lang="ar" if has_arabic(instr or first) else "en")
    if _SEND.search(norm):
        return None
    for rx, kind in ((_MEETING, MEETING), (_PROOFREAD, PROOFREAD), (_SIMPLIFY, SIMPLIFY), (_EXPLAIN, EXPLAIN),
                     (_SUMMARY, SUMMARY), (_DRAFT, DRAFT)):
        m = rx.search(norm)
        if not m:
            continue
        instr, body = _payload(t, rx.search(t))
        if kind == EXPLAIN:
            term = body or t[m.end():].strip(" ؟?:«»\"'")
            term = term.strip(" ؟?:«»\"'")
            if not term or len(term) > 120:
                return None
            return LangTask(EXPLAIN, term, instruction=instr or first, reply_lang="ar" if has_arabic(first) else "en")
        if kind == DRAFT:
            return LangTask(DRAFT, t, instruction=t, reply_lang=rl)      # the whole message is the brief
        if kind in (SUMMARY, MEETING, PROOFREAD, SIMPLIFY) and len(body) < 40:
            return None        # «لخّصلي الملف» with no text: the library path answers it, not this tool
        return LangTask(kind, body, instruction=instr, reply_lang=rl)
    return None


# ---------------------------------------------------------------- protected items

_NUM = re.compile(r"(?<![A-Za-z0-9.])[-+]?\d[\d,]*(?:\.\d+)?")
_LATIN = re.compile(r"[A-Za-z][A-Za-z0-9&+'’\-]*(?:\.[A-Za-z0-9]+)*")
_URL = re.compile(r"https?://\S+|[\w.+-]+@[\w-]+\.[\w.]+")
_EN_COMMON = {
    "i", "a", "an", "the", "and", "or", "of", "to", "in", "on", "for", "at", "by", "with", "is", "are", "be", "it",
    "january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
    "december", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "mr", "mrs", "ms", "dr",
}


def canon_number(raw: str) -> str:
    s = (raw or "").translate(_AR_DIGITS).strip().lstrip("+")
    neg = s.startswith("-")
    s = s.lstrip("-")
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", s):
        s = s.replace(",", "")
    elif "," in s:                           # 3,5 written with a decimal comma
        if re.fullmatch(r"\d+,\d{1,2}", s):
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")
    if "." in s:
        s = s.rstrip("0").rstrip(".") or "0"
    s = s.lstrip("0") or "0"
    if s.startswith("."):
        s = "0" + s
    return ("-" if neg and s != "0" else "") + s


def numbers(text: str) -> list[str]:
    """Every number in the text, canonical (١٬٢٥٠ = 1,250 = 1250; 3.50 = 3.5; 01 = 1). URLs/emails are skipped."""
    t = _URL.sub(" ", (text or "").translate(_AR_DIGITS))
    out = []
    for m in _NUM.finditer(t):
        raw = m.group(0).rstrip(",")
        if raw.startswith(("-", "+")) and m.start() > 0 and t[m.start() - 1].isdigit():
            raw = raw[1:]
        out.append(canon_number(raw))
    return out


def _multiset_missing(src: list[str], out: list[str]) -> list[str]:
    pool = list(out)
    miss = []
    for n in src:
        if n in pool:
            pool.remove(n)
        else:
            miss.append(n)
    return miss


def latin_names(text: str, *, source_lang: str) -> list[str]:
    """Latin tokens that must stay as written. In an Arabic text: every Latin word (QANTS, IBKR, Interactive Brokers).
    In an English text: acronyms, CamelCase, words with digits, and capitalised words not opening a sentence."""
    t = _URL.sub(" ", text or "")
    found: list[str] = []
    if source_lang == "ar":                     # consecutive Latin words are one name: «Interactive Brokers»
        for m in re.finditer(_LATIN.pattern + r"(?:[ \t]+" + _LATIN.pattern + r")*", t):
            w = m.group(0).strip("'’-")
            if len(w) >= 2 and w.lower() not in _EN_COMMON:
                found.append(w)
    else:
        for m in _LATIN.finditer(t):
            w = m.group(0).strip("'’-")
            if len(w) < 2 or w.lower() in _EN_COMMON:
                continue
            before = t[:m.start()].rstrip()
            sentence_start = (not before) or before[-1] in ".!?:\n\"«(" or before.endswith("- ")
            nxt = re.match(r"\s+([A-Z][a-z])", t[m.end():])          # «Allan Obaid …» opening a sentence is a name
            if (re.fullmatch(r"[A-Z0-9&]{2,}", w) or re.search(r"[a-z][A-Z]", w) or re.search(r"\d", w)
                    or (w[0].isupper() and (not sentence_start or nxt))):
                found.append(w)
    seen, uniq = set(), []
    for w in found:
        if w not in seen:
            seen.add(w)
            uniq.append(w)
    return uniq


def load_glossary(path: Path | None = None) -> dict[str, str]:
    """Built-in names plus glossary.json (Arabic -> English). A broken file is ignored, never fatal."""
    g = dict(DEFAULT_GLOSSARY)
    if path is None:
        try:
            from .paths import app_data_dir
            path = app_data_dir() / "glossary.json"
        except Exception:
            path = None
    if path is not None and Path(path).is_file():
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            if isinstance(data, dict):
                g.update({str(k).strip(): str(v).strip() for k, v in data.items() if str(k).strip() and str(v).strip()})
        except Exception:
            pass
    return g


def glossary_hits(text: str, glossary: dict[str, str], *, source_lang: str) -> list[tuple[str, str]]:
    """(source form, required target form) for glossary names in the text; the longest match wins."""
    if source_lang == "ar":
        norm = _norm_ar(text)
        taken: list[tuple[int, int]] = []
        hits = []
        for ar in sorted(glossary, key=len, reverse=True):
            key = _norm_ar(ar)
            for m in re.finditer(r"(?<![\u0600-\u06ff])" + re.escape(key) + r"(?![\u0600-\u06ff])", norm):
                if any(a <= m.start() < b for a, b in taken):
                    continue
                taken.append((m.start(), m.end()))
                if (ar, glossary[ar]) not in hits:
                    hits.append((ar, glossary[ar]))
        return hits
    low = (text or "").lower()
    rev = {v: k for k, v in glossary.items()}
    hits, taken = [], []
    for en in sorted(rev, key=len, reverse=True):
        for m in re.finditer(r"\b" + re.escape(en.lower()) + r"\b", low):
            if any(a <= m.start() < b for a, b in taken):
                continue
            taken.append((m.start(), m.end()))
            if (en, rev[en]) not in hits:
                hits.append((en, rev[en]))
    return hits


@dataclass
class Check:
    numbers_total: int = 0
    numbers_missing: list[str] = field(default_factory=list)
    numbers_added: list[str] = field(default_factory=list)
    names_total: int = 0
    names_missing: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not (self.numbers_missing or self.numbers_added or self.names_missing)

    def problems(self) -> list[str]:
        p = []
        if self.numbers_missing:
            p.append("numbers missing or changed in the output: " + ", ".join(self.numbers_missing))
        if self.numbers_added:
            p.append("numbers that are NOT in the source were added: " + ", ".join(self.numbers_added))
        if self.names_missing:
            p.append("names not kept in their required form: " + ", ".join(self.names_missing))
        return p


def check_output(source: str, output: str, *, kind: str, target: str = "", glossary: dict[str, str] | None = None,
                 allow_new_numbers: bool = False) -> Check:
    """Numbers and names in `source` must survive into `output`. Pure function."""
    glossary = DEFAULT_GLOSSARY if glossary is None else glossary
    src_lang = text_lang(source)
    sn, on = numbers(source), numbers(output)
    c = Check(numbers_total=len(sn))
    c.numbers_missing = _multiset_missing(sn, on)
    if not allow_new_numbers:
        c.numbers_added = sorted(set(on) - set(sn), key=lambda x: on.index(x))
    required: list[tuple[str, str]] = []               # (shown label, form that must appear in the output)
    if kind == TRANSLATE:
        g = glossary_hits(source, glossary, source_lang=src_lang)
        covered_latin = {en.lower() for _, en in g} if src_lang == "ar" else {en.lower() for en, _ in g}
        for a, b in g:
            required.append((f"{a} → {b}", b))
        for w in latin_names(source, source_lang=src_lang):
            if w.lower() in covered_latin or any(w.lower() in x.lower().split() for x in covered_latin):
                continue
            required.append((w, w))
    else:                                                # same-language tools keep every name as written
        for w in latin_names(source, source_lang=src_lang):
            required.append((w, w))
        for a, b in glossary_hits(source, glossary, source_lang=src_lang):
            required.append((a, a))
    c.names_total = len(required)
    out_norm_ar, out_low = _norm_ar(output), (output or "").lower()
    for label, form in required:
        if has_arabic(form):
            ok = re.search(r"(?<![\u0600-\u06ff])" + re.escape(_norm_ar(form)) + r"(?![\u0600-\u06ff])", out_norm_ar)
        else:
            ok = re.search(r"(?<![A-Za-z0-9])" + re.escape(form.lower()) + r"(?![A-Za-z0-9])", out_low)
        if not ok:
            c.names_missing.append(label)
    return c


# ---------------------------------------------------------------- prompts

_RULES = (
    "Keep EVERY number exactly as in the source, in Western digits (0-9): amounts, percentages, dates, times, "
    "quantities, phone and invoice numbers. Never round, convert, spell out, add or drop a number. "
    "Keep names of people, companies, products, tickers and code in their required form (list below). "
    "Do not add facts, explanations or commentary. "
)


def _glossary_lines(pairs: list[tuple[str, str]], names: list[str]) -> str:
    lines = [f"- {a} => {b}" for a, b in pairs] + [f"- {w} => {w} (keep in Latin letters)" for w in names]
    return ("REQUIRED NAME FORMS:\n" + "\n".join(lines) + "\n") if lines else ""


def translate_prompt(target: str, pairs, names) -> str:
    lang = "English" if target == "en" else "Modern Standard Arabic (clear, professional)"
    return (f"You are a professional translator for contracts, business messages, documents and social posts. "
            f"Translate the user's text into {lang}. Preserve the meaning, tone, structure, line breaks, bullets and "
            f"legal/financial terms precisely (use the standard term of the field, not a paraphrase). " + _RULES +
            _glossary_lines(pairs, names) +
            "Output ONLY the translation, nothing before or after it.")


def _same_lang_prompt(kind: str, lang: str, instruction: str) -> str:
    out_lang = "Arabic" if lang == "ar" else "English"
    base = {
        PROOFREAD: ("Proofread the text: fix spelling, grammar and punctuation only, keep the wording, style and "
                    "meaning. Output the corrected text, then a line «---», then a short list of the changes "
                    "(«قبل ← بعد»). If nothing needs fixing, output the text unchanged and «---» «ما في أخطاء»."),
        SIMPLIFY: ("Rewrite the text in very simple words for a busy reader: short sentences, same meaning, same "
                   "facts, nothing added, nothing dropped."),
        SUMMARY: ("Summarise the text: one bottom-line sentence first, then at most 6 short bullet points with the "
                  "key facts. Only facts that are in the text."),
        DRAFT: ("Write the draft the user asks for (a message, reply, post, report, email or letter). It is a DRAFT "
                "for Allan to review; it is not sent anywhere. Use ONLY facts, names and numbers the user gave; where "
                "a needed detail is missing, write a clear placeholder like [التاريخ] instead of inventing it. "
                "Natural, polite, concise; match the requested tone and audience."),
    }[kind]
    return (f"{base} Write in {out_lang}. " + _RULES + (f"\nUser's request: {instruction}" if instruction else ""))


EXPLAIN_PROMPT = (
    "Explain the term for an Arabic-speaking reader in simple Arabic (Levantine-friendly but clear). Keep the term "
    "itself in its original Latin spelling. Give: the plain meaning in one line, how it is used in practice in one or "
    "two lines, and one short example. If the term is ambiguous, give the most common meaning in finance/tech first "
    "and say there are others. If you do not know the term (it may be newer than you), say «ما بعرف هالمصطلح» and do "
    "not invent a meaning. No numbers unless they are part of the standard definition."
)

MEETING_PROMPT = (
    "You turn a meeting transcript into minutes. The transcript lines are numbered [L1], [L2], ... Return ONLY JSON: "
    '{"decisions": [{"text": "...", "lines": [3]}], "tasks": [{"task": "...", "owner": "... or null", '
    '"due": "... or null", "lines": [5]}], "open_questions": [{"text": "...", "lines": [7]}]}. '
    "Every item must cite the line numbers it comes from. Only what was actually said: a suggestion nobody agreed "
    "to is an open question, not a decision. Keep names and numbers exactly. Write the item texts in {lang}."
)


# ---------------------------------------------------------------- running

def _call(model, system: str, user: str, *, max_tokens: int = 3000, temperature: float = 0.1) -> str:
    fn = getattr(model, "converse", None)
    if fn is None:
        raise RuntimeError("no_model")
    return (fn(system, [{"role": "user", "content": user}], max_tokens=max_tokens, temperature=temperature) or "").strip()


def chunks(text: str, limit: int = CHUNK_CHARS) -> list[str]:
    """Split on blank lines, then lines, then sentences; never a piece longer than `limit` unless one word is."""
    text = (text or "").strip()
    if len(text) <= limit:
        return [text] if text else []
    parts, cur = [], ""
    for para in re.split(r"(\n\s*\n)", text):
        if len(cur) + len(para) <= limit:
            cur += para
            continue
        if cur.strip():
            parts.append(cur.strip())
        cur = ""
        if len(para) <= limit:
            cur = para
            continue
        for piece in re.split(r"(?<=[.!?؟。\n])\s+", para):
            if len(cur) + len(piece) + 1 > limit and cur.strip():
                parts.append(cur.strip())
                cur = ""
            cur += piece + " "
    if cur.strip():
        parts.append(cur.strip())
    return parts


_FENCE = re.compile(r"^\s*```[a-z]*\s*|\s*```\s*$")


def _clean(out: str) -> str:
    out = _FENCE.sub("", out or "").strip()
    out = re.sub(r"^(?:translation|الترجمة)\s*[:：]\s*", "", out, flags=re.I)
    return out


@dataclass
class ToolResult:
    kind: str
    text: str                       # the work itself (translation, draft, ...)
    check: Check | None = None
    notes: list[str] = field(default_factory=list)
    repaired: bool = False

    def render(self, lang: str = "ar") -> str:
        lines = [self.text.rstrip()]
        if self.check is not None:
            lines += ["", check_line(self.check, lang, repaired=self.repaired)]
        lines += self.notes
        return "\n".join(lines).strip()


def check_line(c: Check, lang: str = "ar", *, repaired: bool = False) -> str:
    if lang == "ar":
        if c.ok:
            s = f"✅ فحص آلي: الأرقام {c.numbers_total}/{c.numbers_total} مطابقة، الأسماء {c.names_total}/{c.names_total} محفوظة."
            return s + (" (انصلحت بمحاولة تانية)" if repaired else "")
        bits = []
        if c.numbers_missing:
            bits.append("أرقام ناقصة أو متغيرة: " + "، ".join(c.numbers_missing))
        if c.numbers_added:
            bits.append("أرقام مش بالأصل: " + "، ".join(c.numbers_added))
        if c.names_missing:
            bits.append("أسماء مش محفوظة: " + "، ".join(c.names_missing))
        return "⚠️ فحص آلي ما زبط، راجعها قبل ما تستعملها: " + " | ".join(bits)
    if c.ok:
        return f"✅ Auto-check: numbers {c.numbers_total}/{c.numbers_total} match, names {c.names_total}/{c.names_total} kept."
    return "⚠️ Auto-check failed, review before use: " + " | ".join(c.problems())


def translate(model, text: str, target: str, *, glossary: dict[str, str] | None = None) -> ToolResult:
    glossary = load_glossary() if glossary is None else glossary
    out_parts, repaired = [], False
    for piece in chunks(text):
        src_lang = text_lang(piece)
        pairs = glossary_hits(piece, glossary, source_lang=src_lang)
        if src_lang == "en":                       # English -> Arabic: the glossary runs the other way
            pairs = [(en, ar) for en, ar in pairs]
        names = [w for w in latin_names(piece, source_lang=src_lang)
                 if not any(w.lower() in (a + " " + b).lower().split() for a, b in pairs)]
        system = translate_prompt(target, pairs, names)
        out = _clean(_call(model, system, piece, max_tokens=4000))
        c = check_output(piece, out, kind=TRANSLATE, target=target, glossary=glossary)
        if not c.ok:
            fix = _clean(_call(model, system, f"{piece}\n\n---\nYour previous translation:\n{out}\n\n"
                                             f"It has these problems: {'; '.join(c.problems())}. "
                                             "Output the corrected full translation only."))
            c2 = check_output(piece, fix, kind=TRANSLATE, target=target, glossary=glossary)
            if c2.ok or len(c2.problems()) < len(c.problems()):
                out, repaired = fix, True
        out_parts.append(out)
    final = "\n\n".join(out_parts)
    return ToolResult(TRANSLATE, final, check_output(text, final, kind=TRANSLATE, target=target, glossary=glossary),
                      repaired=repaired)


def round_trip(model, text: str, *, glossary: dict[str, str] | None = None) -> dict:
    """Acceptance test helper: translate there and back, and compare the round trip with the original.

    Returns {"forward": ToolResult, "back": ToolResult, "numbers_equal": bool, "names_back": [missing names]}."""
    glossary = load_glossary() if glossary is None else glossary
    src_lang = text_lang(text)
    there = "en" if src_lang == "ar" else "ar"
    fwd = translate(model, text, there, glossary=glossary)
    back = translate(model, fwd.text, src_lang, glossary=glossary)
    same_numbers = sorted(numbers(text)) == sorted(numbers(back.text))
    missing = []
    if src_lang == "ar":
        for ar, _ in glossary_hits(text, glossary, source_lang="ar"):
            if _norm_ar(ar) not in _norm_ar(back.text):
                missing.append(ar)
    for w in latin_names(text, source_lang=src_lang):
        if w.lower() not in back.text.lower():
            missing.append(w)
    return {"forward": fwd, "back": back, "numbers_equal": same_numbers, "names_back": missing}


def same_language(model, task: LangTask) -> ToolResult:
    lang = text_lang(task.payload) if task.kind != DRAFT else task.reply_lang
    system = _same_lang_prompt(task.kind, lang, task.instruction if task.kind != DRAFT else "")
    out = _clean(_call(model, system, task.payload, max_tokens=3000, temperature=0.2 if task.kind == DRAFT else 0.1))
    if task.kind == DRAFT:
        c = check_output(task.payload, out, kind=DRAFT, allow_new_numbers=False)
        c.numbers_missing = []                      # a draft need not repeat every number of the brief
        c.names_missing = []
        res = ToolResult(DRAFT, out, c if c.numbers_added else None)
        res.notes.append("📝 مسودة بس، ما انبعتت لحدا." if task.reply_lang == "ar" else "📝 Draft only, not sent.")
        return res
    body = out.split("\n---\n", 1)[0] if task.kind == PROOFREAD else out
    c = check_output(task.payload, body, kind=task.kind, allow_new_numbers=False)
    if task.kind == SUMMARY:
        c.numbers_missing = []                      # a summary may leave numbers out, it may not invent them
        c.names_missing = []
    if not c.ok:
        fix = _clean(_call(model, system, f"{task.payload}\n\n---\nYour previous output:\n{out}\n\n"
                                          f"Problems: {'; '.join(c.problems())}. Output the corrected version only."))
        fbody = fix.split("\n---\n", 1)[0] if task.kind == PROOFREAD else fix
        c2 = check_output(task.payload, fbody, kind=task.kind, allow_new_numbers=False)
        if task.kind == SUMMARY:
            c2.numbers_missing, c2.names_missing = [], []
        if c2.ok or len(c2.problems()) < len(c.problems()):
            return ToolResult(task.kind, fix, c2, repaired=True)
    return ToolResult(task.kind, out, c)


def explain(model, term: str) -> ToolResult:
    return ToolResult(EXPLAIN, _clean(_call(model, EXPLAIN_PROMPT, term, max_tokens=700, temperature=0.2)))


def number_lines(transcript: str) -> tuple[str, list[str]]:
    lines = [ln.strip() for ln in (transcript or "").splitlines() if ln.strip()]
    if len(lines) == 1:                              # one long block (Whisper output): split into sentences
        lines = [s.strip() for s in re.split(r"(?<=[.!?؟])\s+", lines[0]) if s.strip()]
    return "\n".join(f"[L{i}] {ln}" for i, ln in enumerate(lines, 1)), lines


def _parse_json(raw: str) -> dict:
    m = re.search(r"\{.*\}", raw or "", re.S)
    return json.loads(m.group(0)) if m else {}


def meeting_minutes(model, transcript: str, lang: str = "ar") -> ToolResult:
    numbered, lines = number_lines(transcript)
    raw = _call(model, MEETING_PROMPT.replace("{lang}", "Arabic" if lang == "ar" else "English"), numbered,
                max_tokens=3000)
    try:
        data = _parse_json(raw)
    except Exception:
        data = {}
    return ToolResult(MEETING, *format_minutes(data, lines, lang))


def format_minutes(data: dict, lines: list[str], lang: str = "ar") -> tuple[str, None, list[str], bool]:
    """Render minutes; drop any item whose cited lines do not exist or whose numbers are not in the cited lines."""
    dropped = 0
    out = []

    def valid(item: dict, text_key: str) -> tuple[bool, str]:
        nonlocal dropped
        cites = [int(x) for x in (item.get("lines") or []) if str(x).isdigit() and 1 <= int(x) <= len(lines)]
        text = str(item.get(text_key) or "").strip()
        if not text or not cites:
            dropped += 1
            return False, ""
        src = " ".join(lines[i - 1] for i in cites)
        if _multiset_missing([n for n in numbers(text)], numbers(src)):
            dropped += 1
            return False, ""
        return True, "، ".join(f"س{c}" if lang == "ar" else f"L{c}" for c in cites)

    heads = (("القرارات", "المهام", "أسئلة مفتوحة") if lang == "ar" else ("Decisions", "Tasks", "Open questions"))
    for key, head, text_key in (("decisions", heads[0], "text"), ("tasks", heads[1], "task"),
                                ("open_questions", heads[2], "text")):
        items = []
        for it in data.get(key) or []:
            if not isinstance(it, dict):
                continue
            ok, cite = valid(it, text_key)
            if not ok:
                continue
            extra = ""
            if key == "tasks":
                who = it.get("owner") or ("مين؟ مش واضح" if lang == "ar" else "owner unclear")
                due = it.get("due") or ("بدون موعد" if lang == "ar" else "no date")
                extra = f" — {who} — {due}"
            items.append(f"- {str(it.get(text_key)).strip()}{extra} ({cite})")
        out.append(f"{head}:")
        out += items or ["- " + ("ما في" if lang == "ar" else "none")]
        out.append("")
    notes = []
    if dropped:
        notes.append((f"⚠️ شلت {dropped} بند ما إله سطر بالتفريغ أو رقمه مش بالسطر المذكور."
                      if lang == "ar" else f"⚠️ Dropped {dropped} item(s) with no matching transcript line."))
    return "\n".join(out).strip(), None, notes, False


def run(model, task: LangTask, *, glossary: dict[str, str] | None = None) -> ToolResult:
    if len(task.payload) > MAX_TASK_CHARS:
        msg = (f"النص طويل كتير ({len(task.payload):,} حرف). الحد {MAX_TASK_CHARS:,}؛ قسّمه لأجزاء وابعتها وحدة وحدة."
               if task.reply_lang == "ar" else f"The text is too long ({len(task.payload):,} chars).")
        return ToolResult(task.kind, msg)
    if task.kind == TRANSLATE:
        return translate(model, task.payload, task.target, glossary=glossary)
    if task.kind == EXPLAIN:
        return explain(model, task.payload)
    if task.kind == MEETING:
        return meeting_minutes(model, task.payload, task.reply_lang)
    return same_language(model, task)
