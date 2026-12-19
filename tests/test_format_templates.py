"""The chat prompt gets a format override that matches the request: sections, steps or a verdict."""
from __future__ import annotations

from calibrated_assistant.request_kind import FORMAT_RULES, format_rule, last_user_text


def test_summary_request_gets_sections():
    r = format_rule("بدي تعمل مراجعة لمعلوماتك وتعملي سرد مرتب")
    assert "## <title>" in r and "ignore the 2-5 lines" in r and "instead of filling it in" in r


def test_steps_and_analysis_shapes():
    assert "numbered list" in format_rule("شو خطوات تشغيل عثمان؟")
    assert "الحكم:" in format_rule("حلل هاد الاقتراح")


def test_plain_question_and_small_talk_get_nothing():
    assert format_rule("شو هو MemGPT؟") == "" and format_rule("مرحبا") == ""
    assert FORMAT_RULES["fact"] == ""


def test_last_user_text():
    h = [{"role": "user", "content": "أ"}, {"role": "assistant", "content": "ب"}, {"role": "user", "content": "لخص"}]
    assert last_user_text(h) == "لخص" and last_user_text([]) == ""
