"""Toolkit batch 1 in the chat path: a translation is answered by the language tool, in English, with its check line,
and never routed as a claim or translated back to Arabic (the bug Allan hit on 28 Dec 2026)."""
from test_telegram import OWNER, FakeLlm, make_bot, upd

from calibrated_assistant import telegram_bot as tb

AR = "اتفق علان عبيد مع شركة QANTS على دفع 1,250 دولار قبل 15 يناير 2027، والباقي 3.5% شهريًا."
EN = "Allan Obaid agreed with QANTS to pay $1,250 before January 15, 2027, and the rest at 3.5% per month."


def test_translation_request_is_answered_by_the_tool_in_english(tmp_path):
    model = FakeLlm(route={"kind": "claim", "lang": "ar", "statement": "x"}, chat=EN)
    bot, api, _ = make_bot(tmp_path, model=model)
    bot.handle_update(upd(1, OWNER, "ترجم هالنص للإنجليزي بدون ما تغيّر الأسماء والأرقام: «" + AR + "»"))
    out = api.texts()[-1]
    assert out.startswith(EN)
    assert "✅" in out and "4/4" in out
    assert model.routed == []                       # never sent to the claim router


def test_translation_back_to_arabic(tmp_path):
    model = FakeLlm(chat=AR)
    bot, api, _ = make_bot(tmp_path, model=model)
    bot.handle_update(upd(1, OWNER, "ترجملي للعربي: " + EN))
    out = api.texts()[-1]
    assert out.startswith(AR) and "✅" in out


def test_number_check_command(tmp_path):
    bot, api, _ = make_bot(tmp_path)
    bot.handle_update(upd(1, OWNER, "افحص أرقام التقرير:\nUsers: 900 active users"))
    out = api.texts()[-1]
    assert "فحصت 1 رقم" in out and "بلا مصدر" in out


def test_origin_command_without_matches(tmp_path):
    bot, api, _ = make_bot(tmp_path)
    bot.handle_update(upd(1, OWNER, "شو أصل هالنص: انحسم 50 توقع والتغطية 36% حسب دفتر ميزان"))
    assert "ما لقيت أصل" in api.texts()[-1]


def test_ordinary_chat_still_uses_the_chat_path(tmp_path):
    model = FakeLlm(route={"kind": "chat", "lang": "ar", "statement": ""}, chat="أهلين")
    bot, api, _ = make_bot(tmp_path, model=model)
    bot.handle_update(upd(1, OWNER, "شو رأيك نطلع مشوار؟"))
    assert "أهلين" in api.texts()[-1]


def test_toolkit_kind():
    assert tb.toolkit_kind("افحص أرقام التقرير:") == "numbers"
    assert tb.toolkit_kind("check the numbers:") == "numbers"
    assert tb.toolkit_kind("شو أصل هالنص:") == "origin"
    assert tb.toolkit_kind("شو رأيك؟") is None
