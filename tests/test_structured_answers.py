"""A request for a review / list / summary keeps sections and bullets; a plain question stays short."""
from __future__ import annotations

import json

from calibrated_assistant.books import BOOK_ANSWER_PROMPT, STRUCTURED_BOOK_PROMPT, Hit, grounded_answer
from calibrated_assistant.friend import friendly_book_answer
from calibrated_assistant.request_kind import classify, is_structured

LONG = "## ميزان (1)\n- النقاط = 100×(0.25−(p−o)²)\n- السجل append-only\n\n## ميزان (2)\n" + "- قاعدة.\n" * 40


class Model:
    def __init__(self, answer):
        self.answer, self.prompts = answer, []

    def complete_json(self, system, user, max_tokens=700, temperature=0):
        self.prompts.append((system, max_tokens))
        return json.dumps({"answer": self.answer, "confidence": 0.8, "enough": True,
                           "citations": [{"book_id": "b1", "locator": "§1"}]}, ensure_ascii=False)

    def converse(self, system, messages):
        return "مختصر"


HITS = [Hit("b1", "Lesson: ميزان", "§1", "النقاط = 100×(0.25−(p−o)²)", 5.0, 1, "file")]


def test_classify():
    assert classify("بدي تعمل مراجعة لمعلوماتك وتعملي سرد مرتب") == "summary"
    assert classify("اذكر الحالات الثلاث للإلغاء") == "summary"
    assert classify("خطوات تشغيل السكربت") == "steps"
    assert classify("حلل هالصفقة") == "analysis"
    assert classify("شو هو MemGPT؟") == "fact"
    assert not is_structured("مرحبا")


def test_structured_request_uses_structured_prompt_and_keeps_length():
    m = Model(LONG)
    r = grounded_answer(m, "اعملي سرد مرتب عن كود ميزان", HITS)
    assert m.prompts[0] == (STRUCTURED_BOOK_PROMPT, 1600)
    assert r.structured and "## ميزان (2)" in r.answer and len(r.answer) > 300


def test_structured_answer_is_not_shortened():
    r = grounded_answer(Model(LONG), "لخص كود ميزان", HITS)
    out = friendly_book_answer(r, {"b1": "Lesson: ميزان"}, "ar", Model(LONG))
    assert "## ميزان (1)" in out and "مختصر" not in out


def test_plain_question_stays_short():
    m = Model("x" * 600)
    r = grounded_answer(m, "شو معادلة النقاط بميزان؟", HITS)
    assert m.prompts[0] == (BOOK_ANSWER_PROMPT, 700) and not r.structured
    assert friendly_book_answer(r, {"b1": "Lesson: ميزان"}, "ar", m).startswith("مختصر")


def test_structured_prompt_forbids_filling_gaps():
    assert "NEVER fill the gap" in STRUCTURED_BOOK_PROMPT
    assert "not mentioned in" in STRUCTURED_BOOK_PROMPT


def test_ambiguous_words_do_not_trigger_structure():
    assert classify("كم عدد الأسئلة باليوم؟") == "fact"       # «عدد» = number
    assert classify("ليست هاي القاعدة؟") == "fact"            # «ليست» = is not
    assert classify("شو معادلة النقاط؟") == "fact"            # «النقاط» = the points
    assert classify("جاوبني بنقاط") == "summary"
