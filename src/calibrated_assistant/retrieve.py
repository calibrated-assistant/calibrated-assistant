"""Cross-lingual retrieval over the local library and remembered facts.

Arabic questions must still find English papers and facts. We search the original
wording and an English expansion (proper nouns and arXiv ids kept as they are),
then boost sources whose title or id is named in the question.
"""
from __future__ import annotations

import json
import logging
import re
import weakref

from .books import Hit, Library, tokens
from .ranking import MIN_TITLE_OVERLAP, is_lesson, title_boost, title_overlap


from .friend import detect_lang, reply_lang  # noqa: E402,F401  (Arabic unless a full English sentence)

log = logging.getLogger(__name__)

# arXiv ids; same shape as notes.arxiv_ids, kept here so this module does not import notes at import time.
_ARXIV = re.compile(r"(?i)(?:arxiv\s*[:/]?\s*)?((?:9[1-9]|[0-8]\d)\d{2}\.\d{4,5})(?:v\d+)?")
_LATIN = re.compile(r"[A-Za-z][A-Za-z0-9+\-]{1,40}")
# A tiny Levantine/MSA glossary so expansion still works when the language model is down.
_GLOSSARY = {
    "ذاكره": "memory", "ذاكرة": "memory", "الذاكره": "memory", "الذاكرة": "memory",
    "بيدير": "manages", "يدير": "manages", "اداره": "management", "إدارة": "management",
    "كيف": "how", "شو": "what", "هو": "is", "هي": "is", "وش": "what",
    "وكلاء": "agents", "وكيل": "agent", "ذكاء": "intelligence", "اصطناعي": "artificial",
    "ورقه": "paper", "ورقة": "paper", "بحث": "research", "تخطيط": "planning",
    "اداه": "tool", "أداة": "tool", "أدوات": "tools", "بروتوكول": "protocol",
}

EXPAND_PROMPT = (
    "Turn the user's question into English search keywords for a local library of lessons, notes, books and "
    "research papers (most of it in English). Keep every proper noun, acronym, code name and arXiv id exactly as written "
    "(e.g. MemGPT, ReAct, 2310.08560). Translate the rest into a few English search terms. "
    "Reply with ONLY a JSON object: "
    '{"english":"<short English query>","keywords":["MemGPT","memory"]}.'
)


def arxiv_in(text: str) -> list[str]:
    seen, out = set(), []
    for m in _ARXIV.finditer(text or ""):
        aid = m.group(1)
        if aid not in seen:
            seen.add(aid)
            out.append(aid)
    return out


def extract_entities(text: str) -> list[str]:
    """Proper nouns, acronyms and arXiv ids worth matching exactly against titles and facts."""
    out, seen = [], set()
    for aid in arxiv_in(text or ""):
        if aid not in seen:
            seen.add(aid)
            out.append(aid)
    for w in _LATIN.findall(text or ""):
        # only proper nouns / acronyms / ids (MemGPT, ReAct, LLM, GPT-4), not common words
        if not any(c.isupper() for c in w) and not any(c.isdigit() for c in w):
            continue
        if len(w) < 2:
            continue
        key = w.casefold()
        if key not in seen:
            seen.add(key)
            out.append(w)
    return out


def _glossary_english(question: str) -> str:
    from .books import normalize_ar
    words = []
    for tok in tokens(question):
        words.append(_GLOSSARY.get(tok, _GLOSSARY.get(normalize_ar(tok), "")))
    return " ".join(w for w in words if w)


# Hybrid search: an Arabic question is ALSO searched with its English translation, and the two result lists are
# fused. Translations are cached per question, so the same question (or a re-ask) costs one model call at most.
_TRANSLATION_CACHE: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()   # model -> {question: (en, kws)}
_TRANSLATION_CACHE_MAX = 256
FUSION_BONUS = 1.0          # a passage found by BOTH the Arabic and the English query gets up to this much extra
ENGLISH_SHARE = 3           # at least k // ENGLISH_SHARE slots go to the best English-only hits


def _llm_english(question: str, model) -> tuple[str, str]:
    """(english, keywords) from the model, or ("", "") on any problem. Cached."""
    fn = getattr(model, "complete_json", None) if model is not None else None
    if fn is None:
        return "", ""
    key = " ".join((question or "").split()).casefold()
    try:
        cache = _TRANSLATION_CACHE.setdefault(model, {})
    except TypeError:                     # a model object that cannot be weakly referenced: no cache
        cache = {}
    if key in cache:
        return cache[key]
    try:
        raw = fn(EXPAND_PROMPT, question, max_tokens=200, temperature=0)
        m = re.search(r"\{.*\}", raw or "", re.S)
        obj = json.loads(m.group(0)) if m else {}
        english = " ".join(str(obj.get("english") or "").split())
        kws = obj.get("keywords") or []
        keywords = " ".join(str(x) for x in kws if str(x).strip()) if isinstance(kws, list) else ""
    except Exception as e:
        log.info("query expansion fell back (%s)", type(e).__name__)
        return "", ""
    if len(cache) >= _TRANSLATION_CACHE_MAX:
        cache.pop(next(iter(cache)))
    cache[key] = (english, keywords)
    return english, keywords


def english_queries(question: str, model=None) -> list[str]:
    """The English side of the hybrid search: entity/glossary English plus the model's translation (Arabic only)."""
    q = (question or "").strip()
    if not q or detect_lang(q) != "ar":
        return []
    out: list[str] = []
    ents = extract_entities(q)
    gloss = _glossary_english(q)
    english, keywords = _llm_english(q, model)
    for s in (english, keywords, (" ".join(ents) + " " + gloss).strip() if gloss else ""):
        s = " ".join((s or "").split())
        if s and s.casefold() not in {x.casefold() for x in out}:
            out.append(s)
    return out


def expand_queries(question: str, model=None) -> list[str]:
    """[original, latin/ids, glossary English, optional LLM English] — unique, original first."""
    q = (question or "").strip()
    out, seen = [], set()

    def add(s: str) -> None:
        s = " ".join((s or "").split())
        if s and s.casefold() not in seen:
            seen.add(s.casefold())
            out.append(s)

    add(q)
    ents = extract_entities(q)
    if ents:
        add(" ".join(ents))
    gloss = _glossary_english(q)
    if gloss:
        add((" ".join(ents) + " " + gloss).strip())
    # English questions already match the (English) library; only spend an LLM call for Arabic wording
    if q and detect_lang(q) == "ar":
        english, keywords = _llm_english(q, model)
        add(english)
        add(keywords)
    return out or [q]


def _named_sources(library: Library | None, entities: list[str]) -> set[str]:
    if library is None or not entities:
        return set()
    named = set()
    keys = [e.casefold() for e in entities]
    for b in library.list():
        hay = " ".join((b.title, b.filename or "", b.id, b.source_url or "")).casefold()
        if any(k in hay for k in keys):
            named.add(b.id)
    return named


def _note_has_entity(note, entities: list[str]) -> bool:
    if not entities:
        return False
    hay = (note.fact + " " + (note.topic or "")).casefold()
    return any(e.casefold() in hay for e in entities)


def _semantic_hits(index, question: str, *, library, notes, k: int, top: float = 0.0) -> list[tuple[Hit, float]]:
    """Vector hits as (Hit, bonus). Empty on any problem: the keyword search then stands alone."""
    from . import semantic
    from .notes import note_basis
    try:
        semantic.ensure_synced(index, library=library, notes=notes, skills=semantic_skills())
        found = index.search(question, k=k, kinds=("chunk", "note"))
    except Exception as e:
        log.warning("semantic search skipped (%s)", type(e).__name__)
        return []
    by_note = {}
    if notes is not None and any(v.kind == "note" for v in found):
        by_note = {n.id: n for n in notes.list(limit=5000)}
    out = []
    top_cos = max((v.cosine for v in found), default=0.0)
    for v in found:
        b = semantic.bonus(v.cosine, index.model, top, top_cos, tuning=getattr(index, "tuning", None))
        if b <= 0:
            continue
        if v.kind == "chunk" and library is not None:
            basis = getattr(library, "_basis", {}).get(v.ref, "file")
            out.append((Hit(v.ref, v.title, v.locator, v.text, 0.0, v.ordinal, basis,
                            getattr(library, "_urls", {}).get(v.ref, "")), b))
        elif v.kind == "note" and v.ref in by_note:
            n = by_note[v.ref]
            out.append((Hit(f"note:{n.id}", n.topic or "remembered fact", "note", n.fact, 0.0, 0,
                            note_basis(n, library)), b))
    return out


def semantic_skills():
    """The recipes store to keep in the vector index (None when unavailable)."""
    try:
        from .skills import default_store
        return default_store()
    except Exception:
        return None


def search_knowledge(question: str, *, library: Library | None = None, notes=None,
                     model=None, k: int = 8, min_note_overlap: int = 2, semantic=None) -> list[Hit]:
    """Search sources and remembered facts with the original question and its English expansion.

    With OTHMAN_SEMANTIC=1 (or an index passed as `semantic`), vector hits are ADDED: a passage found by both gets
    its keyword score plus a similarity bonus; a passage only the vectors found enters with the bonus alone."""
    from .notes import note_basis

    has_lib = library is not None and library.list()
    has_notes = notes is not None and notes.count()
    if not has_lib and not has_notes:
        return []
    queries = expand_queries(question, model)
    entities = extract_entities(question)
    named = _named_sources(library, entities)

    merged: dict[tuple[str, str], Hit] = {}

    def keep(h: Hit, extra: float = 0.0) -> None:
        key = (h.book_id, h.locator)
        score = float(h.score) + extra
        if not str(h.book_id).startswith("note:"):
            score += title_boost(h.title, queries)     # a lesson named by the question outranks a book
        cur = merged.get(key)
        if cur is None or score > cur.score:
            merged[key] = Hit(h.book_id, h.title, h.locator, h.text, round(score, 4), h.ordinal,
                              getattr(h, "basis", "file"), getattr(h, "url", ""))

    english = english_queries(question, model)
    en_keys = {q.casefold() for q in english}
    found_by: dict[tuple[str, str], dict[str, float]] = {}   # key -> {"ar": best normalised, "en": ...}

    if library is not None and library.list():
        for q in queries:
            side = "en" if q.casefold() in en_keys else "ar"
            got = library.search(q, k=max(k, 8))
            top_q = max((h.score for h in got), default=0.0) or 1.0
            for h in got:
                slot = found_by.setdefault((h.book_id, h.locator), {})
                slot[side] = max(slot.get(side, 0.0), float(h.score) / top_q)
            for h in got:
                boost = 5.0 if h.book_id in named else 0.0
                # a chunk that itself mentions a named entity is better than a generic one
                if entities and any(e.casefold() in (h.text or "").casefold() or e.casefold() in (h.title or "").casefold()
                                    for e in entities):
                    boost += 2.0
                keep(h, boost)
        # if the question names a unique paper, also search that paper with the English queries
        # a comparison («ReAct vs Toolformer») searches each named paper, so every side has its own evidence
        if 1 <= len(named) <= 3:
            for sid in named:
                for q in queries[1:] or queries:
                    for h in library.search(q, k=k, book_id=sid):
                        keep(h, 5.0)

    # a lesson whose title the question names is searched on its own too, so it is never missed
    if library is not None:
        for b in library.list():
            if is_lesson(b.title) and title_overlap(b.title, queries) >= MIN_TITLE_OVERLAP:
                for q in queries:
                    for h in library.search(q, k=k, book_id=b.id):
                        keep(h)

    if notes is not None and notes.count():
        seen_notes: set[str] = set()
        for q in queries:
            overlap = 1 if extract_entities(q) else min_note_overlap
            for i, n in enumerate(notes.search(q, k=k, min_overlap=overlap)):
                seen_notes.add(n.id)
                boost = 4.0 if _note_has_entity(n, entities) else 0.0
                keep(Hit(book_id=f"note:{n.id}",
                         title=n.topic or "remembered fact",
                         locator="note", text=n.fact, score=1.0 + boost, ordinal=i,
                         basis=note_basis(n, library)), 0.0)
        # entity match even when lexical overlap on the Arabic wording was 0
        if entities:
            for i, n in enumerate(notes.list(limit=5000)):
                if n.id in seen_notes or not _note_has_entity(n, entities):
                    continue
                keep(Hit(book_id=f"note:{n.id}", title=n.topic or "remembered fact",
                         locator="note", text=n.fact, score=5.0, ordinal=i,
                         basis=note_basis(n, library)), 0.0)

    if semantic is None:
        from .semantic import shared_index
        semantic = shared_index()
    if semantic is not None and semantic is not False:
        top = max((h.score for h in merged.values()), default=0.0)
        for h, b in _semantic_hits(semantic, question, library=library, notes=notes, k=max(k, 8), top=top):
            key = (h.book_id, h.locator)
            cur = merged.get(key)
            base = cur.score if cur is not None else 0.0
            src = cur if cur is not None else h
            merged[key] = Hit(src.book_id, src.title, src.locator, src.text, round(base + b, 4), src.ordinal,
                              getattr(src, "basis", "file"), getattr(src, "url", ""))

    # fuse: a passage both the Arabic wording and its English translation found is the strongest evidence
    for key, sides in found_by.items():
        if "ar" in sides and "en" in sides and key in merged:
            h = merged[key]
            bonus = FUSION_BONUS * min(sides["ar"], sides["en"])
            merged[key] = Hit(h.book_id, h.title, h.locator, h.text, round(h.score + bonus, 4), h.ordinal,
                              getattr(h, "basis", "file"), getattr(h, "url", ""))

    hits = sorted(merged.values(), key=lambda h: -h.score)
    # keep a few slots for what ONLY the English translation found: an English lesson must not be crowded out
    # by passages that merely share Arabic words with the question
    if english and len(named) < 2:
        top = hits[:k]
        en_only = [h for h in hits[k:] if set(found_by.get((h.book_id, h.locator), {})) == {"en"}]
        room = max(1, k // ENGLISH_SHARE)
        have = sum(1 for h in top if set(found_by.get((h.book_id, h.locator), {})) == {"en"})
        extra = en_only[:max(0, room - have)]
        if extra:
            keep_n = max(0, k - len(extra))
            return sorted(top[:keep_n] + extra, key=lambda h: -h.score)
    if len(named) >= 2:
        share = max(1, k // (len(named) + 1))
        picked: list[Hit] = []
        for sid in named:
            picked += [h for h in hits if h.book_id == sid][:share]
        rest = [h for h in hits if h not in picked]
        return sorted(picked + rest[:max(0, k - len(picked))], key=lambda h: -h.score)
    return hits[:k]
