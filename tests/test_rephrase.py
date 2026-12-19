"""«أعد الجواب بالقالب» reuses the last answer's excerpts instead of searching again."""
from __future__ import annotations

from calibrated_assistant.books import Hit
from calibrated_assistant.rephrase import LastAnswer, is_rephrase


def test_detects_rephrase_requests():
    for t in ("أعد نفس الجواب بالقالب حرفياً", "عيد الصياغة", "اكتبلي الجواب بالقالب", "rewrite your answer"):
        assert is_rephrase(t), t
    for t in ("شو هو ميزان؟", "اعمل سرد عن الذاكرة", "اعدادات عثمان"):
        assert not is_rephrase(t), t


def test_last_answer_combines_question_and_instruction():
    last = LastAnswer()
    assert not last.available()
    last.remember("كود ميزان (2)", [Hit("b1", "T", "§1", "x", 3.0, 1, "file")])
    q = last.combined("قسم لكل كود")
    assert "كود ميزان (2)" in q and "قسم لكل كود" in q and last.available()


def test_empty_hits_are_not_remembered():
    last = LastAnswer()
    last.remember("سؤال", [])
    assert not last.available()
