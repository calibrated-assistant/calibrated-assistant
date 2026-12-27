"""Cross-lingual retrieval: an Arabic question must still find English papers and facts."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from calibrated_assistant.books import Library, tokens, format_book_answer
from calibrated_assistant.notes import Notes
from calibrated_assistant.retrieve import (
    expand_queries, extract_entities, reply_lang, search_knowledge,
)
from calibrated_assistant.telegram_bot import detect_lang, reply_lang as tg_reply_lang
from tests.test_books import lib
from tests.test_telegram import OWNER, FakeLlm, make_bot, upd

QUESTION = "شو هو MemGPT وكيف بيدير الذاكرة؟"
BOX_BOOKS = Path.home() / ".local/share/calibrated-assistant/books"
BOX_NOTES = Path.home() / ".local/share/calibrated-assistant/notes.sqlite3"

NOBEL = (
    "The 1901 Nobel in physics was awarded to Wilhelm Röntgen. "
    "GPT-4 Turbo MemGPT compared to the gold answers. MemGPT MemGPT MemGPT. "
) * 12
MEMORY = (
    "MemGPT: Towards LLMs as Operating Systems. "
    "MemGPT is a novel LLM system inspired by operating systems. "
    "It pages overflow data from the main context (physical / main memory) to disk-like "
    "external storage, using a hierarchical tiered memory with a working context and a FIFO queue. "
    "Function calls and event-based control flow let MemGPT handle unbounded context. "
) * 8


def _seed(tmp_path) -> Library:
    L = lib(tmp_path)
    f = tmp_path / "memgpt.txt"
    # two far-apart sections: a misleading MemGPT-heavy example, then the real mechanism
    f.write_text(NOBEL + "\n\n" + MEMORY)
    L.add(f, "memgpt-2310.08560.txt", title="MemGPT (2310.08560)")
    return L


def test_arabic_question_mark_is_not_a_token():
    assert "الذاكره؟" not in tokens(QUESTION)
    assert "الذاكره" in tokens(QUESTION)
    assert "memgpt" in tokens(QUESTION)


def test_entities_and_expansion_keep_memgpt_and_add_memory():
    assert extract_entities(QUESTION) == ["MemGPT"]
    qs = expand_queries(QUESTION, model=None)
    assert qs[0] == QUESTION
    assert any("MemGPT" in q for q in qs)
    assert any("memory" in q.lower() for q in qs)
    # common English words are not entities
    assert extract_entities("what is memory paging in an operating system?") == []


def test_reply_language_follows_the_question_not_a_wrong_hint_or_the_sources():
    assert reply_lang(QUESTION, hint="en") == "ar"
    assert tg_reply_lang(QUESTION, hint="en") == "ar"
    assert reply_lang(QUESTION, hint="ar") == "ar"
    assert reply_lang("What is MemGPT?", hint="ar") == "en"   # a full English sentence is the only way to English
    assert reply_lang("شو MemGPT", hint="en") == "ar"          # a router/speech hint never flips Arabic
    for short in ("Ai", "ok", "😀", "AI agents", "ReAct"):
        assert reply_lang(short, hint="en") == "ar"
    assert detect_lang(QUESTION) == "ar"


def test_arabic_query_ranks_memory_mechanism_over_namedrop_examples(tmp_path):
    L = _seed(tmp_path)
    # lexical search on the Arabic wording is dominated by the word "MemGPT" and can prefer the Nobel example
    lexical = L.search(QUESTION)
    assert lexical and "MemGPT" in lexical[0].title
    hits = search_knowledge(QUESTION, library=L, model=None, k=6)
    assert hits
    assert all("2310.08560" in h.title or "MemGPT" in h.title for h in hits[:3])
    blob = " ".join(h.text.lower() for h in hits[:3])
    assert any(w in blob for w in ("pag", "fifo", "hierarchical", "operating system", "unbounded context", "main memory"))
    # the top expanded hit should be about the mechanism, not just the Nobel anecdote
    assert "nobel" not in hits[0].text.lower()


def test_named_fact_is_found_from_the_arabic_question(tmp_path):
    L = _seed(tmp_path)
    notes = Notes(tmp_path / "notes.sqlite3")
    notes.add(
        "MemGPT (arxiv 2310.08560) pages overflow data from the main context to disk-like storage, "
        "like an operating system.",
        topic="MemGPT 2310.08560", origin="claude",
        cites="", library=L,
    )
    hits = search_knowledge(QUESTION, library=L, notes=notes, model=None, k=8)
    note_hits = [h for h in hits if str(h.book_id).startswith("note:")]
    assert note_hits and "pages overflow" in note_hits[0].text
    assert note_hits[0].basis in {"file", "url"}  # linked to the real paper, counts as evidence


def test_router_saying_english_does_not_flip_an_arabic_question(tmp_path):
    L = _seed(tmp_path)
    class M(FakeLlm):
        def complete_json(self, system, user, **kw):
            self.routed.append(user)
            if "Turn the user's question into English" in system:
                return json.dumps({"english": "MemGPT memory management paging",
                                   "keywords": ["MemGPT", "memory", "paging"]})
            if "excerpts" in (system + user).lower() or "Answer the user's question" in system:
                return json.dumps({"answer": "ميم جي بي تي نظام مستوحى من أنظمة التشغيل، وبيرحّل الذاكرة الفائضة زي الصفحات.",
                                   "confidence": 0.86, "enough": True, "citations": []})
            return json.dumps({"kind": "chat", "lang": "en", "statement": ""})

    bot, api, _ = make_bot(tmp_path, model=M(route={"kind": "chat", "lang": "en", "statement": ""}))
    bot.library = L
    bot.handle_update(upd(1, OWNER, QUESTION))
    assert bot.lang_pref[OWNER["id"]] == "ar"
    text = "\n".join(api.texts())
    assert "I don't know" not in text
    assert "Closest passages" not in text
    assert "ما بعرف. ما لقيت إجابة كافية بهاد الكتاب." not in text
    assert "ثقتي" not in text and "المصدر:" not in text          # no labels: one short phrase and one short source line
    # Mizan calibrator α = 0.672: 0.5 + 0.672 * (0.86 - 0.5) = 0.7419 -> 74%
    assert "(ثقة 74٪)" in text and "من: MemGPT" in text
    assert "ميم جي بي تي" in text or "أنظمة التشغيل" in text or "الذاكرة" in text


def test_arabic_idk_message_stays_arabic_even_when_excerpts_are_english(tmp_path):
    L = _seed(tmp_path)
    class M(FakeLlm):
        def complete_json(self, system, user, **kw):
            if "Turn the user's question into English" in system:
                return json.dumps({"english": "MemGPT", "keywords": ["MemGPT"]})
            return json.dumps({"answer": "I don't know.", "confidence": 0.5, "enough": False, "citations": []})

    bot, api, _ = make_bot(tmp_path, model=M(route={"kind": "chat", "lang": "en", "statement": ""}))
    bot.library = L
    bot.handle_update(upd(1, OWNER, QUESTION))
    text = "\n".join(api.texts())
    assert "أهلين، هاي Othman وأنا هون معك" in text and "ثقتي" not in text    # the library had nothing solid: a plain friendly reply, no labels
    assert "I don't know" not in text
    assert "Closest passages" not in text


def test_voice_uses_arabic_voice_when_whisper_says_english_but_transcript_is_arabic(tmp_path, monkeypatch):
    from calibrated_assistant import telegram_bot as tb
    L = _seed(tmp_path)

    class M(FakeLlm):
        def complete_json(self, system, user, **kw):
            if "Turn the user's question into English" in system:
                return json.dumps({"english": "MemGPT memory", "keywords": ["MemGPT", "memory"]})
            if "excerpts" in (system + user).lower() or "Answer the user's question" in system:
                return json.dumps({"answer": "ميم جي بي تي بيدير الذاكرة بطبقات زي نظام التشغيل.",
                                   "confidence": 0.84, "enough": True, "citations": []})
            return json.dumps({"kind": "chat", "lang": "en", "statement": ""})

    bot, api, _ = make_bot(tmp_path, model=M())
    bot.library = L
    api.get_file = lambda file_id: {"file_path": "voice/x.ogg"}
    api.download_file = lambda path, dest, max_bytes=0: Path(dest).write_bytes(b"OggS") or 4
    spoken = []

    def fake_transcribe(path, api_key="", **kw):
        # Whisper sometimes labels Levantine audio as English; the transcript is still Arabic
        return QUESTION, "en"

    def fake_synth(text, dest, lang="en", voice=None):
        spoken.append(lang)
        Path(dest).write_bytes(b"OggSvoice")
        return Path(dest)

    monkeypatch.setattr(tb, "transcribe", fake_transcribe)
    monkeypatch.setattr(tb, "synthesize", fake_synth)
    monkeypatch.setenv("GROQ_API_KEY", "gsk_testkey_not_real_0000000000")
    bot.handle_update({"message": {"chat": {"id": OWNER["id"], "type": "private"}, "from": OWNER,
                                   "voice": {"file_id": "AAA", "duration": 4, "file_size": 2000}}})
    assert bot.lang_pref[OWNER["id"]] == "ar"
    assert spoken == ["ar"]
    text = "\n".join(api.texts())
    assert "I don't know" not in text
    assert "ثقتي:" in text or "ميم جي بي تي" in text


@pytest.mark.skipif(not (BOX_BOOKS / "index.sqlite3").exists(),
                    reason="box library is not present on this machine")
def test_box_library_arabic_memgpt_question_retrieves_the_paper():
    # live regression against the owner's synced library (the paper is a source even if its facts have not arrived)
    L = Library(BOX_BOOKS)
    titles = " ".join(b.title + " " + b.id for b in L.list())
    if "2310.08560" not in titles and "MemGPT" not in titles:
        pytest.skip("MemGPT paper is not in this library")
    notes = Notes(BOX_NOTES) if BOX_NOTES.exists() else None
    hits = search_knowledge(QUESTION, library=L, notes=notes, model=None, k=8)
    assert hits, "retrieval returned nothing for the Arabic MemGPT question"
    assert any("memgpt" in (h.title + h.book_id).lower() or "2310.08560" in (h.title + h.book_id)
               for h in hits[:5])
    blob = " ".join(h.text.lower() for h in hits[:4])
    assert any(w in blob for w in ("pag", "virtual memory", "operating system", "fifo",
                                   "hierarchical", "main context", "unbounded context", "working context"))


def test_comparison_gets_evidence_from_both_named_papers():
    from pathlib import Path
    from calibrated_assistant.books import Library
    from calibrated_assistant.paths import books_dir
    from calibrated_assistant.retrieve import search_knowledge
    import pytest
    d = books_dir()
    if not (Path(d) / "index.sqlite3").exists():
        pytest.skip("no box library")
    lib = Library(d)
    ids = {b.id for b in lib.list()}
    if not {"react-2210-03629-29addded", "toolformer-2302-04761-239a6a40"} <= ids:
        pytest.skip("papers missing")
    hits = search_knowledge("How do the training methods differ between ReAct and Toolformer?", library=lib, k=6)
    got = {h.book_id for h in hits}
    assert "react-2210-03629-29addded" in got and "toolformer-2302-04761-239a6a40" in got
