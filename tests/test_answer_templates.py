"""Fix 8: the answer template for the kind of request (list, fact, steps, analysis) is in the system prompt."""
from __future__ import annotations

import json

import pytest

from calibrated_assistant.books import BOOK_ANSWER_PROMPT, BookAnswer, Hit, grounded_answer
from calibrated_assistant.friend import friendly_book_answer
from calibrated_assistant.request_kind import ANALYSIS, FACT, LIST, STEPS
from calibrated_assistant.templates import TEMPLATES, system_with_template, template_for
from tests.test_telegram import OWNER, FakeLlm, make_bot, upd


@pytest.mark.parametrize("q,kind", [
    ("شو أسباب VOID بدرس كود موقع ميزان (2)؟", LIST),
    ("شو هو MemGPT؟", FACT),
    ("كيف بنصّب البوت؟", STEPS),
    ("حلّل أداء عثمان", ANALYSIS),
])
def test_template_follows_the_request(q, kind):
    k, tpl = template_for(q)
    assert k == kind and tpl == TEMPLATES[kind]
    sysp = system_with_template(BOOK_ANSWER_PROMPT, q)
    assert sysp.startswith(BOOK_ANSWER_PROMPT.rstrip()) and sysp.endswith(TEMPLATES[kind])


def test_every_kind_has_a_template():
    assert set(TEMPLATES) == {LIST, FACT, STEPS, ANALYSIS}
    assert "numbered list with EVERY item" in TEMPLATES[LIST]
    assert "numbered steps" in TEMPLATES[STEPS]


class M:
    def __init__(self):
        self.system = ""
        self.max_tokens = 0

    def complete_json(self, system, user, **kw):
        self.system, self.max_tokens = system, kw.get("max_tokens", 0)
        return json.dumps({"answer": "١. أ\n٢. ب", "confidence": 0.7, "enough": True, "citations": []})


HITS = [Hit("b", "Lesson: x", "#1", "أسباب VOID: السؤال غامض، المصدر مش متاح.", 9.0, 1, "file", "")]


def test_grounded_answer_injects_the_template_and_gives_lists_more_room():
    m = M()
    grounded_answer(m, "شو أسباب VOID؟", HITS, lang="ar")
    assert TEMPLATES[LIST] in m.system and "under 1200 characters" in m.system and m.max_tokens >= 1200
    grounded_answer(m, "شو هو VOID؟", HITS, lang="ar")
    assert TEMPLATES[FACT] in m.system and "under 700 characters" in m.system


def test_list_answers_are_not_shortened_to_four_lines():
    items = "\n".join(f"{i}. سبب رقم {i} مع شرح قصير" for i in range(1, 9))
    r = BookAnswer(items, 0.7, True, [{"book_id": "b", "locator": "#1"}])

    class Short:
        def converse(self, *a, **k):
            return "ملخص قصير"

    assert "8. سبب رقم 8" in friendly_book_answer(r, {"b": "x"}, "ar", Short(), kind=LIST)
    assert friendly_book_answer(r, {"b": "x"}, "ar", Short(), kind=FACT).startswith("ملخص قصير")


def test_chat_answers_get_the_template_too(tmp_path):
    m = FakeLlm(route={"kind": "chat", "lang": "ar", "statement": ""})
    seen = []
    m.converse = lambda system, messages, **kw: seen.append(system) or "١. خطوة"
    bot, api, _ = make_bot(tmp_path, model=m)
    bot.handle_update(upd(1, OWNER, "كيف بنصّب البوت على السيرفر؟"))
    assert any(TEMPLATES[STEPS] in s for s in seen)
