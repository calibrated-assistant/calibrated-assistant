"""Fix 1: hybrid Arabic/English search. An Arabic question is also searched with its English translation,
and the two result lists are fused, so an English lesson is found from Arabic wording even when Arabic
passages that merely share words with the question score far higher on BM25."""
from __future__ import annotations

import json

from calibrated_assistant.retrieve import english_queries, expand_queries, search_knowledge
from tests.test_books import lib

AR_Q = "شو أسباب رفض الإجابة في كود موقع ميزان؟"


class Translator:
    def __init__(self, english="VOID reasons", keywords=("VOID",)):
        self.calls, self.english, self.keywords = 0, english, list(keywords)

    def complete_json(self, system, user, **kw):
        self.calls += 1
        assert "Turn the user's question into English" in system
        return json.dumps({"english": self.english, "keywords": self.keywords})


def _seed(tmp_path):
    L = lib(tmp_path)

    def add(name, text, title):
        f = tmp_path / name
        f.write_text(text)
        L.add(f, name, title=title)

    add("lesson.md", ("Mizan site code: an answer is VOID when the question resolved ambiguously, "
                      "when the source page is unreachable. ") * 4, "Lesson: Mizan site code (2)")
    for i in range(3):   # Arabic text that shares every word with the question but is about something else
        add(f"n{i}.md", ("أسباب رفض الإجابة في كود موقع ميزان البيت الجديد %d. " % i) * 4, f"كتاب {i}")
    for i in range(30):
        add(f"f{i}.md", (f"Unrelated filler text number {i} about gardening, cooking and weather. ") * 4, f"Filler {i}")
    return L


def test_english_side_only_for_arabic_and_cached():
    m = Translator(english="Mizan site code VOID answer reasons")
    assert english_queries("What are the VOID reasons?", m) == []
    assert "Mizan site code VOID answer reasons" in english_queries(AR_Q, m)
    expand_queries(AR_Q, m)
    english_queries(AR_Q, m)
    assert m.calls == 1                       # one model call per question, then the cache


def test_arabic_question_finds_the_english_lesson(tmp_path):
    L = _seed(tmp_path)
    assert all("Lesson" not in h.title for h in L.search(AR_Q, k=3))   # Arabic wording alone: noise only
    hits = search_knowledge(AR_Q, library=L, model=Translator(), k=3)
    assert any(h.title.startswith("Lesson:") for h in hits)


def test_found_by_both_languages_ranks_above_found_by_one(tmp_path):
    L = lib(tmp_path)
    for name, text in (("both.md", "VOID reasons. أسباب رفض الإجابة. " * 4),
                       ("en.md", "VOID reasons only in English here. " * 4)):
        f = tmp_path / name
        f.write_text(text)
        L.add(f, name, title=name)
    hits = search_knowledge("أسباب رفض الإجابة VOID", library=L, model=Translator(), k=4)
    assert hits[0].title == "both.md"


def test_no_model_still_works(tmp_path):
    L = _seed(tmp_path)
    assert isinstance(search_knowledge(AR_Q, library=L, model=None, k=6), list)
