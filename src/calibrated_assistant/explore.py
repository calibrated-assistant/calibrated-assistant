"""Analysis and inspiration — two read-only modes, separate from calibrated yes/no and from memory.

Analysis breaks a topic into points, each with a capped confidence and a source that
must already be in the retrieved excerpts or an allowlisted public fetch. Inspiration
produces labelled IDEAS (not facts), with a novelty/feasibility tag and an optional
spark citation; nothing is written to the notebook or the ledger.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from urllib.parse import urlsplit

from .books import REAL_SOURCE_KINDS, Hit, Library
from .notes import note_basis
from .retrieve import search_knowledge
from . import roles
from .webtool import FetchError, PublicFetcher, check_url

THRESHOLD_DEFAULT, CAP_DEFAULT = 0.55, 0.95
# A claim backed only by the model's own reasoning (no local source, no fetched page) can never be
# as confident as a sourced one. The conclusion is capped by its weakest supporting basis.
REASONING_CAP = 0.70
MAX_TOPIC_CHARS = 4000
MAX_EXCERPT_CHARS = 5000
MAX_FETCH_CHARS = 1800
MAX_PUBLIC_URLS = 3
MAX_POINTS, MAX_QUESTIONS = 8, 6
DEFAULT_IDEAS, MAX_IDEAS = 5, 10

_URL = re.compile(r"https://[^\s<>\"')\]]+", re.I)
_TRAIL = re.compile(r"[.,;:!?؟،]+$")

NOVELTY = {"familiar": ("مألوف", "familiar"), "fresh": ("جديد", "fresh"), "bold": ("جريء", "bold")}
FEASIBLE = {"easy": ("سهل", "easy"), "medium": ("متوسط", "medium"), "hard": ("صعب", "hard")}


from .friend import detect_lang  # noqa: E402,F401  (Arabic unless a full English sentence)


def clamp_n(n, default: int = DEFAULT_IDEAS) -> int:
    try:
        v = int(n)
    except (TypeError, ValueError):
        return default
    return max(1, min(MAX_IDEAS, v))


def clamp_conf(raw, *, threshold: float = THRESHOLD_DEFAULT, cap: float = CAP_DEFAULT) -> tuple[float, bool]:
    try:
        c = float(raw)
    except (TypeError, ValueError):
        c = 0.5
    if c != c or c < 0:  # NaN or negative
        c = 0.5
    c = min(c, cap)
    return round(c, 3), c < threshold


def extract_urls(text: str) -> list[str]:
    out, seen = [], set()
    for raw in _URL.findall(text or ""):
        url = _TRAIL.sub("", raw)
        try:
            check_url(url)
        except FetchError:
            continue
        if url in seen:
            continue
        seen.add(url)
        out.append(url)
        if len(out) >= MAX_PUBLIC_URLS:
            break
    return out


def parse_inspire_args(args: list[str] | tuple[str, ...]) -> tuple[int, str]:
    """`/inspire 7 topic` or `/inspire topic` (default 5)."""
    parts = [a for a in args if str(a).strip()]
    if parts and str(parts[0]).isdigit() and len(parts) > 1:
        return clamp_n(parts[0]), " ".join(parts[1:]).strip()
    return DEFAULT_IDEAS, " ".join(parts).strip()


@dataclass
class Point:
    text: str
    confidence: float
    uncertain: bool
    source_kind: str  # local | public | reasoning
    source: str
    locator: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Analysis:
    topic: str
    lang: str
    points: list[Point]
    conclusion: str
    conclusion_confidence: float
    conclusion_uncertain: bool
    open_questions: list[str]
    what_would_change: str
    fetches: list = field(default_factory=list)
    stub: bool = False

    def to_dict(self) -> dict:
        d = asdict(self)
        d["formatted"] = format_analysis(self)
        return d


@dataclass
class Idea:
    text: str
    novelty: str
    feasibility: str
    sparked_by: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Inspiration:
    topic: str
    lang: str
    ideas: list[Idea]
    stub: bool = False

    def to_dict(self) -> dict:
        d = asdict(self)
        d["kind"] = "ideas"
        d["label"] = roles.IDEAS_TAG
        d["disclaimer"] = _disclaimer(self.lang)
        d["formatted"] = format_inspiration(self)
        return d


# ---------------------------------------------------------------- context

def _clip(s: str, n: int) -> str:
    from .wording import shorten                       # whole sentences, never «…»
    return shorten(s, n)


def gather_context(topic: str, *, library: Library | None = None, notes=None,
                   fetcher_factory=None, model=None) -> tuple[list[Hit], list[dict], dict[str, str]]:
    """Hits (local + notes + public), fetch log, and a map of source_id -> display label."""
    hits: list[Hit] = list(search_knowledge(topic, library=library, notes=notes, model=model, k=8))
    labels: dict[str, str] = {h.book_id: h.title for h in hits}
    if library is not None and library.list():
        for b in library.list():
            labels.setdefault(b.id, b.title)
    fetches: list[dict] = []
    urls = extract_urls(topic)
    factory = fetcher_factory if (fetcher_factory is not None or not urls) else PublicFetcher
    if factory is not None and urls:
        own = False
        if hasattr(factory, "get") and not isinstance(factory, type):
            fetcher = factory
        else:
            fetcher = factory()
            own = True
        try:
            for url in urls:
                host = urlsplit(url).hostname or url
                try:
                    raw = fetcher.get(url)
                    text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
                    text = _clip(text, MAX_FETCH_CHARS)
                    hits.append(Hit(book_id=url, title=host, locator="fetch", text=text, score=1.0, ordinal=0, basis="url"))
                    labels[url] = host
                except (FetchError, OSError, UnicodeError):
                    pass
            fetches = list(getattr(fetcher, "log", []) or [])
        finally:
            if own:
                close = getattr(fetcher, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
    return hits, fetches, labels


def _blocks(hits: list[Hit], labels: dict[str, str]) -> str:
    budget, parts = MAX_EXCERPT_CHARS, []
    for h in hits:
        title = labels.get(h.book_id, h.title)
        block = f"[{title} | {h.locator} | id={h.book_id}]\n{h.text}"
        if sum(len(p) for p in parts) + len(block) > budget:
            break
        parts.append(block)
    return "\n\n".join(parts)


# ---------------------------------------------------------------- model I/O

ANALYZE_PROMPT = (
    "You are Othman (عثمان). Break the user's topic or text into key analytical points. "
    "Use the provided excerpts and public fetches when they apply. You may also reason carefully, "
    "but you must NEVER invent a source, book title, page, or URL that is not in the excerpts. "
    "If a point is only your reasoning, set source_kind to \"reasoning\" and leave source_id empty. "
    "confidence is the probability the point is correct (0.5 to 1.0). Be conservative: a reasoning-only point "
    "is capped at 0.70, and the conclusion cannot be more confident than its weakest supporting point. "
    "Reply with ONLY a JSON object: "
    '{"points":[{"text":"<one point>","confidence":0.0,"source_kind":"local|public|reasoning",'
    '"source_id":"<id or empty>","locator":"<page/section or empty>"}],'
    '"conclusion":"<short overall conclusion>",'
    '"conclusion_confidence":0.0,'
    '"open_questions":["<question>"],'
    '"what_would_change":"<what evidence would change the conclusion>"}.'
)

INSPIRE_PROMPT = (
    "You are Othman (عثمان). Generate FRESH IDEAS and suggestions about the topic — not facts, not advice "
    "presented as true. Clearly imaginative. If an excerpt sparked an idea, set source_id to that excerpt's id "
    "(only an id that appears in the excerpts). Otherwise leave source_id empty. "
    "novelty is familiar, fresh, or bold. feasibility is easy, medium, or hard. "
    "Reply with ONLY a JSON object: "
    '{"ideas":[{"text":"<the idea>","novelty":"familiar|fresh|bold","feasibility":"easy|medium|hard",'
    '"source_id":"<id or empty>","locator":"<or empty>"}]}.'
)


LANG_RULE = {
    "ar": ("LANGUAGE: the user wrote in Arabic. Write EVERY text value in the JSON (points, conclusion, "
           "open_questions, what_would_change, ideas) in Arabic, in clear simple Arabic that a Palestinian reader "
           "understands. Do not answer in English. Keep JSON keys, enum values, ids, numbers and URLs as they are. "),
    "en": "LANGUAGE: write every text value in English. ",
}

TRANSLATE_PROMPT = (
    "Translate ONLY the human-readable string values of this JSON object into {language}. "
    "Keep every key, number, enum value (local/public/reasoning, familiar/fresh/bold, easy/medium/hard), "
    "source_id, locator and URL exactly unchanged. Keep the same number of items in the same order. "
    "Reply with ONLY the JSON object."
)


def _arabic_share(texts: list[str]) -> float:
    ar = la = 0
    for t in texts:
        for c in str(t or ""):
            if "\u0600" <= c <= "\u06ff":
                ar += 1
            elif c.isascii() and c.isalpha():
                la += 1
    return ar / (ar + la) if (ar + la) else 1.0


def _wrong_language(texts: list[str], lang: str) -> bool:
    texts = [t for t in texts if str(t or "").strip()]
    if not texts:
        return False
    share = _arabic_share(texts)
    return share < 0.5 if lang == "ar" else share > 0.5


def _ensure_lang(model, obj: dict, texts_of, lang: str, merge) -> dict:
    """If the model ignored the language rule, ask it once to translate the text fields (numbers kept from the original)."""
    if not _wrong_language(texts_of(obj), lang):
        return obj
    language = "Arabic (clear, simple, understandable to a Palestinian reader)" if lang == "ar" else "English"
    try:
        fixed = _complete(model, TRANSLATE_PROMPT.format(language=language),
                          json.dumps(obj, ensure_ascii=False), max_tokens=1600, temperature=0)
    except Exception:
        return obj
    if _wrong_language(texts_of(fixed), lang):
        return obj
    return merge(obj, fixed)


def _complete(model, system: str, user: str, *, max_tokens: int, temperature: float = 0) -> dict:
    fn = getattr(model, "complete_json", None)
    if fn is None:
        raise RuntimeError("no_model")
    try:
        raw = fn(system, user, max_tokens=max_tokens, temperature=temperature)
    except TypeError:
        raw = fn(system, user, max_tokens=max_tokens)
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        raise ValueError("no JSON object in model output")
    obj = json.loads(m.group(0))
    if not isinstance(obj, dict):
        raise ValueError("JSON was not an object")
    return obj


def _allowed(hits: list[Hit], fetches: list[dict]) -> set[str]:
    ids = {h.book_id for h in hits}
    for e in fetches:
        if e.get("ok") and e.get("url"):
            ids.add(e["url"])
    return ids


def _source_of(kind: str, sid: str, locator: str, labels: dict[str, str], allowed: set[str],
               hits: list[Hit]) -> tuple[str, str, str]:
    """Return (kind, display, locator) after dropping invented citations."""
    sid = (sid or "").strip()
    locator = (locator or "").strip()
    kind = (kind or "").strip().lower()
    if kind == "public" and sid in allowed and sid.startswith("https://"):
        return "public", labels.get(sid) or urlsplit(sid).hostname or sid, sid
    if sid in allowed and not sid.startswith("https://"):
        # confirm locator if the model named one; otherwise keep the first matching hit's locator
        loc = locator
        if locator and not any(h.book_id == sid and h.locator == locator for h in hits):
            loc = next((h.locator for h in hits if h.book_id == sid), locator)
        label = labels.get(sid, sid)
        display = f"{label} — {loc}" if loc else label
        return "local", display, loc
    if kind == "public" or (sid.startswith("https://") and sid not in allowed):
        return "reasoning", "", ""
    if sid and sid not in allowed:
        return "reasoning", "", ""
    return "reasoning", "", locator if False else ""


def basis_cap(kind: str, cap: float = CAP_DEFAULT) -> float:
    """Highest confidence a claim with this kind of basis may carry."""
    return min(cap, REASONING_CAP) if kind == "reasoning" else cap


def _analysis_texts(obj: dict) -> list[str]:
    out = [p.get("text", "") for p in (obj.get("points") or []) if isinstance(p, dict)]
    out += [obj.get("conclusion", "")] + [str(q) for q in (obj.get("open_questions") or [])]
    out.append(obj.get("what_would_change", ""))
    return [str(t or "") for t in out]


def _merge_analysis(orig: dict, fixed: dict) -> dict:
    """Take translated wording, keep the original confidences, sources and structure."""
    out = dict(orig)
    op, fp = orig.get("points") or [], fixed.get("points") or []
    pts = []
    for i, p in enumerate(op):
        p = dict(p) if isinstance(p, dict) else p
        if isinstance(p, dict) and i < len(fp) and isinstance(fp[i], dict) and str(fp[i].get("text") or "").strip():
            p["text"] = fp[i]["text"]
        pts.append(p)
    out["points"] = pts
    for k in ("conclusion", "what_would_change"):
        if str(fixed.get(k) or "").strip():
            out[k] = fixed[k]
    if isinstance(fixed.get("open_questions"), list) and fixed["open_questions"]:
        out["open_questions"] = fixed["open_questions"]
    return out


def _idea_texts(obj: dict) -> list[str]:
    return [str(i.get("text") or "") for i in (obj.get("ideas") or []) if isinstance(i, dict)]


def _merge_ideas(orig: dict, fixed: dict) -> dict:
    out = dict(orig)
    oi, fi = orig.get("ideas") or [], fixed.get("ideas") or []
    ideas = []
    for i, idea in enumerate(oi):
        idea = dict(idea) if isinstance(idea, dict) else idea
        if isinstance(idea, dict) and i < len(fi) and isinstance(fi[i], dict) and str(fi[i].get("text") or "").strip():
            idea["text"] = fi[i]["text"]
        ideas.append(idea)
    out["ideas"] = ideas
    return out


def analyze(model, topic: str, *, library: Library | None = None, notes=None,
            fetcher_factory=None, threshold: float = THRESHOLD_DEFAULT, cap: float = CAP_DEFAULT,
            lang: str | None = None) -> Analysis:
    topic = (topic or "").strip()[:MAX_TOPIC_CHARS]
    lang = lang or detect_lang(topic)
    if len(topic) < 3:
        raise ValueError("topic too short")
    hits, fetches, labels = gather_context(topic, library=library, notes=notes, fetcher_factory=fetcher_factory, model=model)
    if getattr(model, "complete_json", None) is None and getattr(model, "is_stub", False):
        msg = "ما عندي نموذج لغوي شغّال، فما بقدر أحلّل هلأ." if lang == "ar" else "I have no language model, so I cannot analyse this right now."
        return Analysis(topic, lang, [], msg, 0.5, True, [], "", fetches=fetches, stub=True)
    model = roles.for_mode(model, "expert", topic=topic, kind="analyze")     # role layer (brief item 1)
    excerpts = _blocks(hits, labels)
    user = f"Topic:\n{topic}\n\nExcerpts:\n{excerpts or '(none)'}\n\n{LANG_RULE[lang]}"
    try:
        obj = _complete(model, LANG_RULE[lang] + ANALYZE_PROMPT, user, max_tokens=1200, temperature=0)
        obj = _ensure_lang(model, obj, _analysis_texts, lang, _merge_analysis)
    except Exception:
        msg = "ما قدرت أكمّل التحليل هلأ. جرّب كمان شوي." if lang == "ar" else "I could not finish the analysis right now. Please try again shortly."
        return Analysis(topic, lang, [], msg, 0.5, True, [], "", fetches=fetches, stub=False)
    allowed = _allowed(hits, fetches)
    basis_of = {h.book_id: getattr(h, "basis", "file") for h in hits}
    caps: list[float] = []
    points: list[Point] = []
    for raw in (obj.get("points") or [])[:MAX_POINTS]:
        if not isinstance(raw, dict):
            continue
        text = _clip(raw.get("text") or "", 400)
        if not text:
            continue
        kind, display, loc = _source_of(raw.get("source_kind"), raw.get("source_id") or raw.get("source"),
                                        raw.get("locator") or "", labels, allowed, hits)
        pcap = basis_cap(kind, cap)
        sid = str(raw.get("source_id") or raw.get("source") or "").strip()
        if kind == "local" and basis_of.get(sid, "file") not in REAL_SOURCE_KINDS:
            # a note, the user's own text or text an assistant wrote is not evidence: cap it like inference
            pcap = min(pcap, REASONING_CAP)
            if basis_of.get(sid) == "preprint":         # AI radar: a preprint is a claim, not a fact
                from .books import PREPRINT_NOTE_AR, PREPRINT_NOTE_EN
                url = next((getattr(h, "url", "") for h in hits if h.book_id == sid), "")
                display += " — " + (PREPRINT_NOTE_AR if lang == "ar" else PREPRINT_NOTE_EN) + (f" {url}" if url else "")
            else:
                display += " — " + (("معلومة محفوظة" if basis_of.get(sid) == "note" else "نص مكتوب، مش مصدر أصلي")
                                    if lang == "ar" else
                                    ("remembered fact" if basis_of.get(sid) == "note" else "written text, not an original source"))
        caps.append(pcap)
        conf, uncertain = clamp_conf(raw.get("confidence"), threshold=threshold, cap=pcap)
        source = display if kind != "reasoning" else ("استدلال فقط" if lang == "ar" else "reasoning only")
        points.append(Point(text, conf, uncertain, kind, source, loc))
    # the conclusion rests on the points: it cannot beat the cap of the weakest basis among them
    # (no points at all = nothing but reasoning)
    ccap = min(caps or [basis_cap("reasoning", cap)])
    cconf, cunc = clamp_conf(obj.get("conclusion_confidence"), threshold=threshold, cap=ccap)
    conclusion = _clip(obj.get("conclusion") or "", 500)
    if not conclusion and not points:
        conclusion = "ما قدرت أستخرج نقاط كافية." if lang == "ar" else "I could not extract enough points."
        cunc = True
        cconf = 0.5
    questions = [_clip(q, 200) for q in (obj.get("open_questions") or []) if str(q).strip()][:MAX_QUESTIONS]
    change = _clip(obj.get("what_would_change") or "", 400)
    return Analysis(topic, lang, points, conclusion, cconf, cunc, questions, change, fetches=fetches)


def inspire(model, topic: str, *, n: int = DEFAULT_IDEAS, library: Library | None = None,
            notes=None, lang: str | None = None) -> Inspiration:
    topic = (topic or "").strip()[:MAX_TOPIC_CHARS]
    lang = lang or detect_lang(topic)
    n = clamp_n(n)
    if len(topic) < 3:
        raise ValueError("topic too short")
    # Inspiration may draw on sources, but never writes to them. No public fetches by default
    # (ideas should not be dressed up as live-data claims).
    hits, _, labels = gather_context(topic, library=library, notes=notes, fetcher_factory=None, model=model)
    if getattr(model, "complete_json", None) is None and getattr(model, "is_stub", False):
        return Inspiration(topic, lang, [], stub=True)
    model = roles.for_mode(model, "inspiration", topic=topic, kind="inspire")   # role layer; ideas, not facts
    excerpts = _blocks(hits, labels)
    user = (f"Topic:\n{topic}\nNumber of ideas wanted: {n}\n\nExcerpts (optional sparks):\n{excerpts or '(none)'}"
            f"\n\n{LANG_RULE[lang]}")
    try:
        obj = _complete(model, LANG_RULE[lang] + INSPIRE_PROMPT + f" Give exactly {n} ideas.", user,
                        max_tokens=1200, temperature=0.7)
        obj = _ensure_lang(model, obj, _idea_texts, lang, _merge_ideas)
    except Exception:
        return Inspiration(topic, lang, [])
    allowed = {h.book_id for h in hits}
    ideas: list[Idea] = []
    for raw in (obj.get("ideas") or [])[:n]:
        if not isinstance(raw, dict):
            continue
        text = _clip(raw.get("text") or "", 400)
        if not text:
            continue
        nov = str(raw.get("novelty") or "fresh").strip().lower()
        fea = str(raw.get("feasibility") or "medium").strip().lower()
        if nov not in NOVELTY:
            nov = "fresh"
        if fea not in FEASIBLE:
            fea = "medium"
        sid = str(raw.get("source_id") or "").strip()
        loc = str(raw.get("locator") or "").strip()
        sparked = ""
        if sid in allowed:
            label = labels.get(sid, sid)
            sparked = f"{label} — {loc}" if loc else label
        ideas.append(Idea(text, nov, fea, sparked))
    return Inspiration(topic, lang, ideas)


# ---------------------------------------------------------------- formatting (Telegram + MCP `formatted`)

def _pct(c: float) -> str:
    return str(int(round(100 * float(c))))


def _disclaimer(lang: str) -> str:
    return "أفكار، مش حقائق. ما interprétها كإجابات موزونة ولا بتنحفظ بذاكرة عثمان." if False else (
        "أفكار، مش حقائق. ما بتتنحسب إجابات موزونة، وما بتنحفظ بذاكرة عثمان." if lang == "ar"
        else "Ideas, not facts. These are not calibrated answers and are not saved to Othman's memory."
    )


def format_analysis(result: Analysis) -> str:
    lang = result.lang
    if result.stub and not result.points:
        return result.conclusion
    lines = []
    if lang == "ar":
        lines.append(f"تحليل: {_clip(result.topic, 160)}")
    else:
        lines.append(f"Analysis: {_clip(result.topic, 160)}")
    lines.append("")
    for i, p in enumerate(result.points, 1):
        flag = " — مش مؤكد" if (p.uncertain and lang == "ar") else (" — uncertain" if p.uncertain else "")
        conf = f"{_pct(p.confidence)}%"
        src = p.source or ("استدلال فقط" if lang == "ar" else "reasoning only")
        if lang == "ar":
            lines.append(f"{i}) {p.text}\n   الثقة: {conf}{flag}\n   المصدر: {src}")
        else:
            lines.append(f"{i}) {p.text}\n   confidence: {conf}{flag}\n   source: {src}")
        lines.append("")
    if result.conclusion:
        cflag = " — مش مؤكد" if (result.conclusion_uncertain and lang == "ar") else (
            " — uncertain" if result.conclusion_uncertain else "")
        if lang == "ar":
            lines.append(f"الخلاصة ({_pct(result.conclusion_confidence)}%{cflag}): {result.conclusion}")
        else:
            lines.append(f"Conclusion ({_pct(result.conclusion_confidence)}%{cflag}): {result.conclusion}")
    if result.open_questions:
        lines.append("")
        lines.append("أسئلة مفتوحة:" if lang == "ar" else "Open questions:")
        for q in result.open_questions:
            lines.append(f"• {q}")
    if result.what_would_change:
        lines.append("")
        label = "شو ممكن يغيّر الخلاصة:" if lang == "ar" else "What evidence would change this:"
        lines.append(f"{label} {result.what_would_change}")
    if any(p.source_kind == "reasoning" for p in result.points):
        lines.append("")
        cap = _pct(REASONING_CAP)
        lines.append(f"ملاحظة: النقاط اللي مصدرها «استدلال فقط» سقف ثقتها {cap}%، والخلاصة ما بتتعدّى أضعف أساس إلها. "
                     "ضيف مصدر (كتاب أو رابط) لترتفع الثقة." if lang == "ar" else
                     f"Note: reasoning-only points are capped at {cap}%, and the conclusion cannot exceed its weakest basis. "
                     "Add a source (a book or a link) to raise confidence.")
    return "\n".join(lines).strip()


def format_inspiration(result: Inspiration) -> str:
    lang = result.lang
    if result.stub and not result.ideas:
        return ("ما عندي نموذج لغوي شغّال، فما بقدر أطلع أفكار هلأ." if lang == "ar"
                else "I have no language model, so I cannot suggest ideas right now.")
    if not result.ideas:
        return ("ما قدرت أطلّع أفكار هلأ. جرّب كمان شوي." if lang == "ar"
                else "I could not produce ideas right now. Please try again shortly.")
    lines = [f"💡 {roles.IDEAS_TAG}", _disclaimer(lang), ""]
    if lang == "ar":
        lines.append(f"أفكار عن: {_clip(result.topic, 160)}")
    else:
        lines.append(f"Ideas about: {_clip(result.topic, 160)}")
    lines.append("")
    for i, idea in enumerate(result.ideas, 1):
        nov = NOVELTY[idea.novelty][0 if lang == "ar" else 1]
        fea = FEASIBLE[idea.feasibility][0 if lang == "ar" else 1]
        tag = f"{nov} · {fea}"
        lines.append(f"{i}) {idea.text}\n   [{tag}]")
        if idea.sparked_by:
            spark = "مستوحى من" if lang == "ar" else "sparked by"
            lines.append(f"   {spark}: {idea.sparked_by}")
        lines.append("")
    return "\n".join(lines).strip()


# ---------------------------------------------------------------- solutions & inspiration (Allan's rule 27/12/2026)
# Three paths that are really different, one of them unconventional; for each: what breaks it and when to drop it;
# real examples only with a source id that was actually given (no invented stories); no number without a source.

N_PATHS = 3

PATHS_PROMPT = (
    "You are Othman (عثمان). For the PROBLEM give EXACTLY 3 solution paths that are genuinely different from each "
    "other (different mechanism, not three versions of one idea). Exactly one of them must be unconventional "
    "(kind \"unconventional\"); the others are \"conventional\". For each path: what would break it (breaks), and the "
    "measurable signal to abandon it (drop_when). Examples must be REAL and documented in the excerpts: give the "
    "excerpt id in source_id; if no excerpt documents an example, give no example. Never invent a story, a company, "
    "a case or a number. Do not write any number that is not in an excerpt. "
    "Reply with ONLY a JSON object: "
    '{"paths":[{"title":"...","how":"...","kind":"conventional|unconventional","breaks":"...","drop_when":"...",'
    '"examples":[{"text":"...","source_id":"<excerpt id>","locator":"<or empty>"}]}]}.'
)

_SENTENCE_SPLIT = re.compile(r"(?<=[.!؟?\n])\s+")


def _drop_unsourced_numbers(text: str) -> tuple[str, bool]:
    """Remove sentences that state a number (a figure needs a source). Returns (text, removed_any)."""
    keep, removed = [], False
    for sent in _SENTENCE_SPLIT.split(text or ""):
        if re.search(r"[0-9٠-٩]", sent):
            removed = True
            continue
        keep.append(sent)
    return " ".join(x.strip() for x in keep if x.strip()), removed


@dataclass
class SolutionPath:
    title: str
    how: str
    kind: str                     # conventional | unconventional
    breaks: str
    drop_when: str
    examples: list[dict] = field(default_factory=list)   # [{"text", "source"}] each with a REAL source
    removed_numbers: bool = False


@dataclass
class Solutions:
    problem: str
    lang: str
    paths: list[SolutionPath]
    stub: bool = False

    def problems(self) -> list[str]:
        out = []
        if len(self.paths) < N_PATHS:
            out.append(f"طلع {len(self.paths)} مسار بس من {N_PATHS}")
        n_unc = sum(1 for p in self.paths if p.kind == "unconventional")
        if n_unc != 1:
            out.append("لازم يكون في مسار واحد غير مألوف بالضبط" + (f" (طلع {n_unc})" if n_unc else ""))
        out += [f"المسار {i} ناقصه «شو بيكسره» أو «متى نتركه»" for i, p in enumerate(self.paths, 1)
                if not (p.breaks and p.drop_when)]
        return out


def normalize_paths(obj: dict, problem: str, lang: str, allowed: set[str], labels: dict[str, str]) -> Solutions:
    paths: list[SolutionPath] = []
    for raw in (obj.get("paths") or [])[:N_PATHS]:
        if not isinstance(raw, dict) or not str(raw.get("title") or "").strip():
            continue
        removed = False
        fields = {}
        for k, n in (("title", 120), ("how", 400), ("breaks", 240), ("drop_when", 240)):
            v, r = _drop_unsourced_numbers(_clip(str(raw.get(k) or ""), n))
            fields[k], removed = v, removed or r
        kind = "unconventional" if str(raw.get("kind") or "").strip().lower() == "unconventional" else "conventional"
        examples = []
        for ex in raw.get("examples") or []:
            if not isinstance(ex, dict):
                continue
            sid = str(ex.get("source_id") or "").strip()
            if sid not in allowed:                 # no documented source: no example (never an invented story)
                continue
            loc = str(ex.get("locator") or "").strip()
            label = labels.get(sid, sid)
            examples.append({"text": _clip(str(ex.get("text") or ""), 240),
                             "source": f"{label} — {loc}" if loc else label})
        if fields["title"]:
            paths.append(SolutionPath(fields["title"], fields["how"], kind, fields["breaks"], fields["drop_when"],
                                      examples[:2], removed))
    return Solutions(problem, lang, paths)


def solution_paths(model, problem: str, *, library: Library | None = None, notes=None,
                   lang: str | None = None) -> Solutions:
    problem = (problem or "").strip()[:MAX_TOPIC_CHARS]
    lang = lang or detect_lang(problem)
    if len(problem) < 3:
        raise ValueError("problem too short")
    hits, _, labels = gather_context(problem, library=library, notes=notes, fetcher_factory=None, model=model)
    if getattr(model, "complete_json", None) is None and getattr(model, "is_stub", False):
        return Solutions(problem, lang, [], stub=True)
    model = roles.for_mode(model, "inspiration", topic=problem, kind="inspire")
    user = f"PROBLEM:\n{problem}\n\nExcerpts (the only allowed sources):\n{_blocks(hits, labels) or '(none)'}\n\n{LANG_RULE[lang]}"
    try:
        obj = _complete(model, LANG_RULE[lang] + PATHS_PROMPT, user, max_tokens=1400, temperature=0.6)
    except Exception:
        return Solutions(problem, lang, [])
    return normalize_paths(obj, problem, lang, {h.book_id for h in hits}, labels)


def format_solutions(res: Solutions) -> str:
    if res.stub and not res.paths:
        return "ما عندي نموذج لغوي شغّال، فما بقدر أطلع مسارات هلأ."
    if not res.paths:
        return "ما قدرت أطلّع مسارات هلأ. جرّب كمان شوي."
    lines = [f"🧩 مسارات حل: {_clip(res.problem, 160)}", "أفكار مش حقائق، وكل مثال إله مصدر من مكتبتك.", ""]
    for i, p in enumerate(res.paths, 1):
        tag = "غير مألوف" if p.kind == "unconventional" else "مألوف"
        lines.append(f"{i}) {p.title} [{tag}]")
        if p.how:
            lines.append(f"   كيف: {p.how}")
        lines.append(f"   شو بيكسره: {p.breaks or '⚠️ مش محدد'}")
        lines.append(f"   متى نتركه: {p.drop_when or '⚠️ مش محدد'}")
        if p.examples:
            lines += [f"   مثال حقيقي: {e['text']} (المصدر: {e['source']})" for e in p.examples]
        else:
            lines.append("   مثال حقيقي: ما لقيت مثال موثّق بمكتبتك، فما حطيت مثال.")
        if p.removed_numbers:
            lines.append("   (شلت جملة فيها رقم بلا مصدر.)")
        lines.append("")
    for prob in res.problems():
        lines.append(f"⚠️ {prob}")
    return "\n".join(lines).strip()
