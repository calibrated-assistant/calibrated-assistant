"""Fix 6 (12 Dec 2026 test): every question gets a clean context, with no leftovers from the previous one.
The thread is kept, but it reaches the model only for a clear follow-up."""
from calibrated_assistant.context import context_for, is_followup

from test_telegram import FakeLlm, OWNER, make_bot, upd


def test_followup_detection():
    for t in ("اشرح أكتر", "ليش؟", "طيب والتاني؟", "كمان مثال", "شو قصدك بالبند التاني؟", "وضحلي اللي قلته",
              "why?", "elaborate please", "what about the second one?", "your previous answer was wrong"):
        assert is_followup(t), t
    for t in ("شو تاريخ اليوم؟", "معيار ERC-8004 موجود؟", "حلّل: كيف بتقيس إنه وكيل معاير؟",
              "بروتوكول MCP أطلقته Anthropic سنة 2024", "Is Paris in France?", ""):
        assert not is_followup(t), t


def test_context_is_only_the_current_question_unless_followup():
    hist = [{"role": "user", "content": "ERC-8004 موجود؟"}, {"role": "assistant", "content": "غلط · ثقة 80٪"},
            {"role": "user", "content": "شو تاريخ اليوم؟"}]
    assert context_for(hist, "شو تاريخ اليوم؟") == [{"role": "user", "content": "شو تاريخ اليوم؟"}]
    hist[-1] = {"role": "user", "content": "ليش؟"}
    assert context_for(hist, "ليش؟") == hist                         # a follow-up keeps the thread
    long = [{"role": "user" if i % 2 == 0 else "assistant", "content": str(i)} for i in range(11)]
    assert len(context_for(long, "اشرح أكتر")) == 6                   # at most 3 exchanges
    assert context_for([], "سؤال") == [{"role": "user", "content": "سؤال"}]


def test_bot_does_not_leak_the_previous_question_into_a_new_one(tmp_path):
    m = FakeLlm(route={"kind": "chat", "lang": "ar", "statement": ""}, chat="جواب")
    bot, api, _ = make_bot(tmp_path, model=m)
    bot.handle_update(upd(1, OWNER, "اختبار خبير وكلاء: شو هو نمط ReAct؟"))
    bot.handle_update(upd(2, OWNER, "حلّل: كيف بتقيس إنه وكيل معاير؟"))
    seen = m.conversations[-1]
    assert seen == [{"role": "user", "content": "حلّل: كيف بتقيس إنه وكيل معاير؟"}]
    assert not any("ReAct" in x["content"] for x in seen)


def test_bot_keeps_the_thread_for_a_real_followup(tmp_path):
    m = FakeLlm(route={"kind": "chat", "lang": "ar", "statement": ""}, chat="جواب أول")
    bot, api, _ = make_bot(tmp_path, model=m)
    bot.handle_update(upd(1, OWNER, "شو هو نمط ReAct؟"))
    bot.handle_update(upd(2, OWNER, "اشرح أكتر"))
    seen = m.conversations[-1]
    assert [x["role"] for x in seen] == ["user", "assistant", "user"]
    assert "ReAct" in seen[0]["content"] and seen[-1]["content"] == "اشرح أكتر"


def test_history_is_still_recorded_for_display(tmp_path):
    m = FakeLlm(route={"kind": "chat", "lang": "ar", "statement": ""}, chat="جواب")
    bot, api, _ = make_bot(tmp_path, model=m)
    bot.handle_update(upd(1, OWNER, "سؤال أول"))
    bot.handle_update(upd(2, OWNER, "سؤال تاني مستقل"))
    assert len(bot.history[OWNER["id"]]) == 4                        # nothing is deleted, only not sent
