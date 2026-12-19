"""Cross-lingual retrieval over the local library and remembered facts.

Arabic questions must still find English papers and facts. We search the original
wording and an English expansion (proper nouns and arXiv ids kept as they are),
then boost sources whose title or id is named in the question.
"""
from __future__ import annotations

import json
import logging
import re

from .books import Hit, Library, tokens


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
    "Turn the user's question into English search keywords for a local library of research papers, "
    "lessons and project notes (AI agents, the Mizan benchmark, QANTS, trading). Keep every proper noun, acronym and arXiv id exactly as written "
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
    fn = getattr(model, "complete_json", None) if model is not None else None
    # English questions already match the (English) library; only spend an LLM call for Arabic wording
    if fn is not None and q and detect_lang(q) == "ar":
        try:
            raw = fn(EXPAND_PROMPT, q, max_tokens=200, temperature=0)
            m = re.search(r"\{.*\}", raw or "", re.S)
            obj = json.loads(m.group(0)) if m else {}
            add(str(obj.get("english") or ""))
            kws = obj.get("keywords") or []
            if isinstance(kws, list):
                add(" ".join(str(x) for x in kws if str(x).strip()))
        except Exception as e:
            log.info("query expansion fell back (%s)", type(e).__name__)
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


# words too common to tell one title from another
_TITLE_STOP = {"lesson", "درس", "من", "في", "على", "عن", "مع", "the", "and", "for", "of", "to", "in", "on", "dec",
               "2025", "2026", "شو", "هو", "هي", "كيف", "بدي", "اعمل", "اعملي", "انت"}


def _significant(text: str) -> set[str]:
    from .books import tokens as _tok
    return {t for t in _tok(text) if len(t) >= 3 and t not in _TITLE_STOP}


def _titled_sources(library: Library | None, question: str, *, min_shared: int = 2) -> set[str]:
    """Sources whose TITLE shares at least two distinctive words with the question.

    Lessons are often titled in Arabic («كود موقع ميزان (2): ... قاعدة الإلغاء») while their body is mixed, and
    only the first chunk carries the title, so an Arabic question that names the lesson must still reach it
    (19 Dec 2026: «كود موقع ميزان (2) قاعدة الإلغاء» returned five unrelated chunks and not the lesson)."""
    if library is None:
        return set()
    q = _significant(question)
    if len(q) < min_shared:
        return set()
    out = set()
    for b in library.list():
        shared = q & _significant(b.title or "")
        if len(shared) >= min_shared:
            out.add(b.id)
    return out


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
    titled = _titled_sources(library, question) - named

    merged: dict[tuple[str, str], Hit] = {}

    def keep(h: Hit, extra: float = 0.0) -> None:
        key = (h.book_id, h.locator)
        score = float(h.score) + extra
        cur = merged.get(key)
        if cur is None or score > cur.score:
            merged[key] = Hit(h.book_id, h.title, h.locator, h.text, round(score, 4), h.ordinal,
                              getattr(h, "basis", "file"), getattr(h, "url", ""))

    if library is not None and library.list():
        for q in queries:
            for h in library.search(q, k=max(k, 8)):
                boost = 5.0 if h.book_id in named else (4.0 if h.book_id in titled else 0.0)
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
        # a lesson named by its (Arabic) title: search inside it with every wording, the original first
        if 1 <= len(titled) <= 3:
            for sid in titled:
                for q in queries:
                    for h in library.search(q, k=k, book_id=sid):
                        keep(h, 4.0)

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

    hits = sorted(merged.values(), key=lambda h: -h.score)
    if len(named) >= 2:
        share = max(1, k // (len(named) + 1))
        picked: list[Hit] = []
        for sid in named:
            picked += [h for h in hits if h.book_id == sid][:share]
        rest = [h for h in hits if h not in picked]
        return sorted(picked + rest[:max(0, k - len(picked))], key=lambda h: -h.score)
    return hits[:k]
