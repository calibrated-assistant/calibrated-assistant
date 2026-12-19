"""An Arabic question that names a lesson by its title must reach that lesson, not unrelated chunks."""
from __future__ import annotations

from calibrated_assistant.retrieve import _titled_sources, search_knowledge
from tests.test_books import lib

LESSON = (
    "# كود موقع ميزان (2): المجمّع اليومي والحَلّ وقاعدة الإلغاء v2\n\n"
    "## قاعدة الإلغاء\n- VOID بثلاث حالات بس، أولها المصدر ما أعطى قيمة خلال 72 ساعة.\n"
) + ("- قيمة ناقصة أو متأخرة = pending.\n" * 20)
NOISE = ("Tool execution rejected. Approval-gated function tool spans store a rejection message. " * 30)


def _seed(tmp_path):
    L = lib(tmp_path)
    L.add_text("Lesson: كود موقع ميزان (2): المجمّع اليومي والحَلّ وقاعدة الإلغاء v2", LESSON, filename="mizan2.md")
    L.add_text("OpenAI Practical Guide to Building Agents", NOISE, filename="guide.md")
    return L


def test_titled_sources_matches_arabic_title(tmp_path):
    L = _seed(tmp_path)
    ids = _titled_sources(L, "كود موقع ميزان (2) قاعدة الإلغاء")
    assert len(ids) == 1
    assert "ميزان" in L.get(next(iter(ids))).title


def test_one_shared_word_is_not_enough(tmp_path):
    L = _seed(tmp_path)
    assert _titled_sources(L, "شو هو ميزان؟") == set()


def test_arabic_question_ranks_the_lesson_first(tmp_path):
    L = _seed(tmp_path)
    hits = search_knowledge("كود موقع ميزان (2) قاعدة الإلغاء", library=L, semantic=False)
    assert hits and "ميزان" in hits[0].title
