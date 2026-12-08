"""Easy buttons: a persistent Arabic keyboard, a short follow-up question, inline buttons under answers."""
from calibrated_assistant import tasks as tm
from calibrated_assistant import ui
from tests.test_telegram import OWNER, STRANGER, FakeLlm, make_bot, upd


def cb(i, user, data, chat_id=None):
    return {"update_id": i, "callback_query": {"id": f"cb{i}", "from": user, "data": data,
                                               "message": {"message_id": 1, "chat": {"id": chat_id or user["id"], "type": "private"}}}}


def mk(tmp_path):
    bot, api, model = make_bot(tmp_path, model=FakeLlm(route={"kind": "chat", "lang": "ar", "statement": ""}))
    bot.tasks = tm.TaskStore(tmp_path / "tasks.sqlite3")
    return bot, api, model


def test_keyboard_has_five_arabic_buttons_with_tools():
    # Dec 2026: a fifth button «🧰 الأدوات» opens every capability with one tap (was four buttons)
    labels = [b["text"] for row in ui.MAIN_KEYBOARD["keyboard"] for b in row]
    assert labels == ["💬 احكي", "🧰 الأدوات", "⏰ ذكّرني", "📋 مهامي", "🔊 الصوت"]
    assert ui.MAIN_KEYBOARD["is_persistent"] and ui.MAIN_KEYBOARD["resize_keyboard"]


def test_start_shows_a_short_menu_with_the_keyboard(tmp_path):
    bot, api, _ = mk(tmp_path)
    bot.handle_update(upd(1, OWNER, "/start"))
    assert api.markups[-1] == ui.MAIN_KEYBOARD and len(api.texts()[-1]) < 300


def test_talk_button_just_says_go_ahead(tmp_path):
    bot, api, _ = mk(tmp_path)
    bot.handle_update(upd(1, OWNER, ui.BTN_TALK))
    assert api.texts()[-1] == ui.FOLLOW_UP["talk"] and 111 not in bot.pending
    bot.handle_update(upd(2, OWNER, "مرحباً عثمان علان بحكي معك"))
    assert api.texts()[-1] == "أهلين، هاي Othman وأنا هون معك" and bot.tasks.list() == []      # plain chat, never a task


def test_old_keyboard_buttons_still_work(tmp_path):
    bot, api, _ = mk(tmp_path)
    for i, b in enumerate((ui.BTN_THINK, ui.BTN_REFLECT, ui.BTN_BOOKS, ui.BTN_HELP), 1):
        n = len(api.sent)
        bot.handle_update(upd(i, OWNER, b))
        assert len(api.sent) > n
    assert bot.tasks.list() == []


def test_remind_button_asks_then_creates_a_reminder(tmp_path):
    bot, api, _ = mk(tmp_path)
    bot.handle_update(upd(3, OWNER, ui.BTN_REMIND))
    assert api.texts()[-1] == ui.FOLLOW_UP["remind"]
    bot.handle_update(upd(4, OWNER, "بعد ساعة أراجع الصفقات"))
    assert bot.tasks.list(limit=1)[0].kind == "reminder"
    assert "#" not in api.texts()[-1]


def test_a_command_cancels_the_waiting_question(tmp_path):
    bot, api, _ = mk(tmp_path)
    bot.handle_update(upd(1, OWNER, ui.BTN_REMIND))
    bot.handle_update(upd(2, OWNER, "/tasks"))
    assert 111 not in bot.pending


def test_pending_question_expires_after_ten_minutes(tmp_path):
    t = [1000.0]
    bot, api, _ = make_bot(tmp_path, clock=lambda: t[0])
    bot.tasks = tm.TaskStore(tmp_path / "tasks.sqlite3")
    bot.handle_update(upd(1, OWNER, ui.BTN_REMIND))
    t[0] += 11 * 60
    bot.handle_update(upd(2, OWNER, "مرحبا كيف الحال اليوم"))
    assert bot.tasks.list() == []                                   # an ordinary chat, not a reminder


def test_voice_button_toggles(tmp_path):
    bot, api, _ = mk(tmp_path)
    bot.handle_update(upd(1, OWNER, ui.BTN_VOICE))
    assert bot.voice_on[111] is True
    bot.handle_update(upd(2, OWNER, ui.BTN_VOICE))
    assert bot.voice_on[111] is False


def test_tasks_button(tmp_path):
    bot, api, _ = mk(tmp_path)
    n = len(api.sent)
    bot.handle_update(upd(1, OWNER, ui.BTN_TASKS))
    assert len(api.sent) > n


def test_answers_carry_only_two_inline_buttons_and_more_gives_a_fuller_answer(tmp_path):
    bot, api, model = mk(tmp_path)
    bot.handle_update(upd(1, OWNER, "مرحباً عثمان علان بحكي معك"))
    data = [(b["text"], b["callback_data"]) for row in api.markups[-1]["inline_keyboard"] for b in row]
    assert [t for t, _ in data] == ["أكتر", "اسمعها 🔊"]
    k = next(d for _, d in data if d.startswith("k|"))
    bot.handle_update(cb(2, OWNER, k))
    assert api.answered == ["cb2"] and bot.tasks.list() == []        # «أكتر» answers in the chat, no task
    assert "وسّعلي أكتر" in model.conversations[-1][-1]["content"]


def test_expired_button_gets_a_polite_note(tmp_path):
    bot, api, _ = mk(tmp_path)
    bot.handle_update(cb(1, OWNER, "k|m999"))
    assert "انتهت" in api.texts()[-1]


def test_strangers_and_garbage_callbacks_are_ignored(tmp_path):
    bot, api, _ = mk(tmp_path)
    bot.handle_update(cb(1, STRANGER, "k|m1"))
    bot.handle_update(cb(2, OWNER, "zzz"))
    assert api.sent == [] and bot.tasks.list() == []


def test_cancel_button_under_a_task(tmp_path):
    bot, api, _ = mk(tmp_path)
    t = bot.tasks.add("think", "ما هي المعايرة في التنبؤ")
    bot.handle_update(cb(1, OWNER, f"c|{t.id}"))
    assert bot.tasks.get(t.id).status == "canceled" or bot.tasks.get(t.id).cancel_requested
    assert "إلغاء" in api.texts()[-1]


def test_callback_data_fits_telegrams_limit():
    assert len(ui.task_cancel_markup("t" * 12)["inline_keyboard"][0][0]["callback_data"].encode()) <= 64
    assert ui.parse_callback("k|m3") == ("k", "m3") and ui.parse_callback("x|1") is None


def test_command_menu_is_short_arabic_with_latin_names():
    assert all(c[0].isascii() and c[0].islower() for c in ui.COMMANDS_AR)
    assert [c[0] for c in ui.COMMANDS_AR] == ["tools", "remind", "tasks", "think", "academy", "voice", "help", "start"]
    assert any("ذكّرني" in c[1] for c in ui.COMMANDS_AR)


def test_tools_button_opens_a_panel_and_each_tool_works_with_one_tap(tmp_path):
    bot, api, model = mk(tmp_path)
    bot.handle_update(upd(1, OWNER, "🧰 الأدوات"))
    data = [b["callback_data"] for row in api.markups[-1]["inline_keyboard"] for b in row]
    assert data == [f"t|{k}" for k, _ in ui.TOOLS]
    assert all(len(d.encode()) <= 64 for d in data)
    # a tool that needs a question asks for it, and the next message becomes the input
    bot.handle_update(cb(2, OWNER, "t|analyze"))
    cid = OWNER["id"]
    assert "حلّل" in api.texts()[-1] and bot.pending[cid][0] == "analyze"
    sent = []
    bot._command = lambda cid, cmd, args, lang: sent.append((cmd, " ".join(args)))
    bot.handle_update(upd(3, OWNER, "سوق الوكلاء"))
    assert sent == [("/analyze", "سوق الوكلاء")]


def test_unknown_tool_callback_is_ignored():
    assert ui.parse_callback("t|rm-rf") is None and ui.parse_callback("t|think") == ("t", "think")


def test_bare_think_from_the_menu_asks_for_the_question(tmp_path):
    bot, api, model = mk(tmp_path)
    bot.handle_update(upd(1, OWNER, "/think"))
    assert "بعمق" in api.texts()[-1] and bot.pending[OWNER["id"]][0] == "think"
