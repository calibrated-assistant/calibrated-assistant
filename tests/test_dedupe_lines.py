"""Fix 6: repeated lines are removed before text goes to the model or to the owner."""
from __future__ import annotations

import json

from calibrated_assistant.books import BookAnswer, Hit, format_book_answer, grounded_answer
from calibrated_assistant.textclean import dedupe_lines


def test_repeats_are_removed_first_kept():
    text = "أسباب VOID:\n1. السؤال كان غامض\n2. المصدر مش متاح\n3. السؤال كان غامض.\n- المصدر مش متاح"
    assert dedupe_lines(text) == "أسباب VOID:\n1. السؤال كان غامض\n2. المصدر مش متاح"


def test_case_spaces_and_tashkeel_do_not_hide_a_repeat():
    assert dedupe_lines("The source is DOWN\nthe  source is down.") == "The source is DOWN"
    assert dedupe_lines("المَصدر مش متاح\nالمصدر مش متاح") == "المَصدر مش متاح"


def test_blank_lines_collapse_and_short_or_verdict_lines_stay():
    assert dedupe_lines("a long first line\n\n\n\nsecond line here\n\n") == "a long first line\n\nsecond line here"
    assert dedupe_lines("—\n—") == "—\n—"
    v = "1) أ\n   ← صح · ثقة 80٪\n2) ب\n   ← صح · ثقة 80٪"
    assert dedupe_lines(v) == v


def test_shared_seen_set_across_blocks():
    seen: set[str] = set()
    assert dedupe_lines("line one is here\nline two is here", seen) == "line one is here\nline two is here"
    assert dedupe_lines("line two is here\nline three is here", seen) == "line three is here"


class M:
    def __init__(self):
        self.user = ""

    def complete_json(self, system, user, **kw):
        self.user = user
        return json.dumps({"answer": "١. السؤال غامض جدا\n٢. المصدر مش متاح\n٣. السؤال غامض جدا",
                           "confidence": 0.7, "enough": True, "citations": [{"book_id": "b", "locator": "#1"}]})


def test_grounded_answer_sends_overlap_once_and_returns_no_repeats():
    shared = "المصدر مش متاح للتحقق"
    # each passage names the question's subject (أسباب VOID), so a relevance filter keeps both
    hits = [Hit("b", "Lesson: x", "#1", "أسباب VOID: السؤال غامض جدا\n" + shared, 9.0, 1, "file", ""),
            Hit("b", "Lesson: x", "#2", shared + "\nمن أسباب VOID كمان: الوقت خلص قبل الإرسال", 8.0, 2, "file", "")]
    m = M()
    res = grounded_answer(m, "شو أسباب VOID؟", hits, lang="ar")
    assert m.user.count(shared) == 1
    assert res.answer.count("السؤال غامض جدا") == 1


def test_formatted_answer_has_no_repeated_lines():
    r = BookAnswer("نفس السطر بالضبط\nنفس السطر بالضبط", 0.7, True, [{"book_id": "b", "locator": "#1"}])
    out = format_book_answer("ar", r, {"b": "Lesson: x"})
    assert out.count("نفس السطر بالضبط") == 1


def test_telegram_send_answer_drops_repeated_lines(tmp_path):
    from tests.test_telegram import OWNER, make_bot
    bot, api, _ = make_bot(tmp_path)
    bot._send_answer(OWNER["id"], "سطر أول مهم\nسطر تاني مهم\nسطر أول مهم", "ar", "سؤال")
    assert api.texts()[-1] == "سطر أول مهم\nسطر تاني مهم"
