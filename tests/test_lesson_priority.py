"""Fix 2: a lesson whose title («Lesson: ...») the question names outranks books on the same subject."""
from __future__ import annotations

from calibrated_assistant.ranking import is_lesson, title_boost, title_overlap
from calibrated_assistant.retrieve import search_knowledge
from tests.test_books import lib

Q = "شو أسباب VOID بدرس كود موقع ميزان (2)؟"


def test_lesson_prefix_detection():
    assert is_lesson("Lesson: كود موقع ميزان (2)")
    assert is_lesson("lesson - Mizan")
    assert is_lesson("درس: الذاكرة")
    assert not is_lesson("Lessons learned from agents")
    assert not is_lesson("كود موقع ميزان")


def test_lesson_title_match_weighs_more_than_book_title_match():
    lesson = title_boost("Lesson: كود موقع ميزان (2)", [Q])
    book = title_boost("كود موقع ميزان (2)", [Q])
    assert title_overlap("Lesson: كود موقع ميزان (2)", [Q]) == 1.0
    assert lesson > book > 0
    # a lesson the question does not name gets only the small base boost
    assert title_boost("Lesson: Telegram bot setup", [Q]) == 0.5
    assert title_boost("Some unrelated book", [Q]) == 0.0


def _add(L, tmp_path, name, text, title):
    f = tmp_path / name
    f.write_text(text)
    L.add(f, name, title=title)


def test_named_lesson_ranks_first(tmp_path):
    L = lib(tmp_path)
    # the book repeats the question's words far more often than the lesson does
    _add(L, tmp_path, "book.md", ("أسباب VOID في كود موقع ميزان، شرح عام طويل. " * 30), "كتاب البرمجة الكبير")
    _add(L, tmp_path, "lesson.md", ("أسباب VOID: السؤال غامض، المصدر مش متاح، الوقت خلص. " * 2),
         "Lesson: كود موقع ميزان (2)")
    plain = L.search(Q, k=4)
    assert not plain[0].title.startswith("Lesson:")          # BM25 alone prefers the long book
    hits = search_knowledge(Q, library=L, model=None, k=4)
    assert hits[0].title.startswith("Lesson:")


def test_named_lesson_is_found_even_outside_the_general_top_k(tmp_path):
    L = lib(tmp_path)
    for i in range(12):
        _add(L, tmp_path, f"b{i}.md", f"أسباب VOID كود موقع ميزان رقم {i}. " * 20, f"كتاب {i}")
    _add(L, tmp_path, "lesson.md", "VOID لما المصدر مش متاح. " * 3, "Lesson: كود موقع ميزان (2)")
    hits = search_knowledge(Q, library=L, model=None, k=3)
    assert any(h.title.startswith("Lesson:") for h in hits)
