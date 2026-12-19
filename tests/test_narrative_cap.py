"""Fix 5: list / recount / summary answers are capped at 0.75 confidence (they were shown at 92% and 85%
while missing items). Fact answers keep their cap."""
from __future__ import annotations

import json

import pytest

from calibrated_assistant.books import NARRATIVE_CAP, Hit, format_book_answer, grounded_answer
from calibrated_assistant.request_kind import ANALYSIS, FACT, LIST, STEPS, request_kind


@pytest.mark.parametrize("q,kind", [
    ("شو أسباب VOID بدرس كود موقع ميزان (2)؟", LIST),
    ("لخّصلي الدرس", LIST),
    ("عدّدلي شروط ميزان", LIST),
    ("What are the reasons for VOID?", LIST),
    ("Summarize the lesson", LIST),
    ("كيف بنصّب البوت؟", STEPS),
    ("How do I install it?", STEPS),
    ("حلّل أداء عثمان", ANALYSIS),
    ("قارن بين ReAct و Toolformer", ANALYSIS),
    ("Why is it void?", ANALYSIS),
    ("شو هو MemGPT؟", FACT),
    ("What is MemGPT?", FACT),
    ("كيف بيدير MemGPT الذاكرة؟", FACT),
])
def test_request_kind(q, kind):
    assert request_kind(q) == kind


class M:
    def __init__(self, conf):
        self.conf = conf

    def complete_json(self, system, user, **kw):
        return json.dumps({"answer": "١. السؤال غامض ٢. المصدر مش متاح", "confidence": self.conf, "enough": True,
                           "citations": [{"book_id": "lesson", "locator": "§1"}]})


HITS = [Hit("lesson", "Lesson: كود موقع ميزان (2)", "§1", "أسباب VOID: السؤال غامض، المصدر مش متاح.", 9.0, 1, "file", "")]


def test_list_answer_is_capped_at_075():
    assert NARRATIVE_CAP == 0.75
    res = grounded_answer(M(0.92), "شو أسباب VOID بدرس كود موقع ميزان (2)؟", HITS, lang="ar")
    assert not res.idk and res.confidence == 0.75
    assert "ثقتي: 75%" in format_book_answer("ar", res, {})


def test_fact_answer_keeps_its_confidence():
    res = grounded_answer(M(0.92), "شو هو VOID؟", HITS, lang="ar")
    assert res.confidence == 0.92


def test_summary_task_confidence_is_capped(tmp_path):
    from calibrated_assistant import taskrun
    from tests.test_books import lib
    L = lib(tmp_path)
    f = tmp_path / "lesson.md"
    f.write_text("أسباب VOID: السؤال غامض، المصدر مش متاح، الوقت خلص. " * 10)
    L.add(f, "lesson.md", title="Lesson: كود موقع ميزان (2)")

    class T:
        params, request, lang = {"source": "كود موقع ميزان"}, "", "ar"

    class C:
        def step(self, *_a, **_k):
            pass

    class SM:
        def complete_json(self, system, user, **kw):
            return json.dumps({"summary": "ملخص", "key_points": ["نقطة"], "coverage": 0.95})

    text, conf, _ = taskrun.run_summarize(SM(), T(), C(), library=L, cap=0.95)
    assert conf == 0.75
