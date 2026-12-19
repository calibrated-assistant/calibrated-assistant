"""A line repeated in one answer is shown once."""
from __future__ import annotations

from calibrated_assistant.friend import with_confidence
from calibrated_assistant.wording import dedupe_lines


def test_repeated_line_is_dropped():
    t = "حالات الإلغاء: أ، ب، ج.\nسطر ثاني\nحالات الإلغاء: أ، ب، ج."
    assert dedupe_lines(t) == "حالات الإلغاء: أ، ب، ج.\nسطر ثاني"


def test_spacing_and_diacritics_do_not_hide_a_repeat():
    assert dedupe_lines("مرحبًا يا علان\nمرحبا  يا علان!") == "مرحبًا يا علان"


def test_blank_lines_collapse_and_distinct_lines_stay():
    assert dedupe_lines("أ\n\n\nب") == "أ\n\nب"


def test_chat_reply_is_deduped_before_the_confidence_line():
    out, c = with_confidence("نفس الجملة\nنفس الجملة\n[[ثقة: 70]]")
    assert out.count("نفس الجملة") == 1 and c == 0.7
