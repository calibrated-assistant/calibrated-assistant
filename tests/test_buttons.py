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


def test_keyboard_has_the_big_arabic_buttons():
    labels = [b["text"] for row in ui.MAIN_KEYBOARD["keyboard"] for b in row]
    assert labels == [ui.BTN_THINK, ui.BTN_REFLECT, ui.BTN_TASKS, ui.BTN_REMIND, ui.BTN_BOOKS, ui.BTN_VOICE, ui.BTN_HELP]
    assert ui.MAIN_KEYBOARD["is_persistent"] and ui.MAIN_KEYBOARD["resize_keyboard"]


def test_start_shows_a_short_menu_with_the_keyboard(tmp_path):
    bot, api, _ = mk(tmp_path)
    bot.handle_update(upd(1, OWNER, "/start"))
    assert api.markups[-1] == ui.MAIN_KEYBOARD and len(api.texts()[-1]) < 700


def test_think_button_asks_then_takes_the_next_message_as_the_topic(tmp_path):
    bot, api, _ = mk(tmp_path)
    bot.handle_update(upd(1, OWNER, ui.BTN_THINK))
    assert api.texts()[-1] == ui.FOLLOW_UP["think"] and bot.pending[111][0] == "think"
    bot.handle_update(upd(2, OWNER, "هل بدخل صفقة خيارات قبل الأرباح؟"))
    t = bot.tasks.list(limit=1)[0]
    assert t.kind == "think" and "الأرباح" in t.request and 111 not in bot.pending
    assert api.markups[-1] and "c|" in str(api.markups[-1])          # a cancel button under the ack


def test_reflect_and_remind_buttons(tmp_path):
    bot, api, _ = mk(tmp_path)
    bot.handle_update(upd(1, OWNER, ui.BTN_REFLECT))
    bot.handle_update(upd(2, OWNER, "كيف بحسّن انضباطي في التداول"))
    assert bot.tasks.list(limit=1)[0].kind == "reflect"
    bot.handle_update(upd(3, OWNER, ui.BTN_REMIND))
    assert api.texts()[-1] == ui.FOLLOW_UP["remind"]
    bot.handle_update(upd(4, OWNER, "بعد ساعة أراجع الصفقات"))
    assert bot.tasks.list(limit=1)[0].kind == "reminder"


def test_a_command_cancels_the_waiting_question(tmp_path):
    bot, api, _ = mk(tmp_path)
    bot.handle_update(upd(1, OWNER, ui.BTN_THINK))
    bot.handle_update(upd(2, OWNER, "/tasks"))
    assert 111 not in bot.pending


def test_pending_question_expires_after_ten_minutes(tmp_path):
    t = [1000.0]
    bot, api, _ = make_bot(tmp_path, clock=lambda: t[0])
    bot.tasks = tm.TaskStore(tmp_path / "tasks.sqlite3")
    bot.handle_update(upd(1, OWNER, ui.BTN_THINK))
    t[0] += 11 * 60
    bot.handle_update(upd(2, OWNER, "مرحبا كيف الحال اليوم"))
    assert bot.tasks.list() == []                                   # an ordinary chat, not a deep-think task


def test_voice_button_toggles(tmp_path):
    bot, api, _ = mk(tmp_path)
    bot.handle_update(upd(1, OWNER, ui.BTN_VOICE))
    assert bot.voice_on[111] is True
    bot.handle_update(upd(2, OWNER, ui.BTN_VOICE))
    assert bot.voice_on[111] is False


def test_tasks_and_books_and_help_buttons(tmp_path):
    bot, api, _ = mk(tmp_path)
    for i, b in enumerate((ui.BTN_TASKS, ui.BTN_BOOKS, ui.BTN_HELP), 1):
        n = len(api.sent)
        bot.handle_update(upd(i, OWNER, b))
        assert len(api.sent) > n


def test_answers_carry_inline_buttons_and_deeper_queues_a_task(tmp_path):
    bot, api, _ = mk(tmp_path)
    bot.handle_update(upd(1, OWNER, "مرحباً عثمان علان بحكي معك"))
    m = api.markups[-1]
    data = [b["callback_data"] for row in m["inline_keyboard"] for b in row]
    assert any(d.startswith("k|") for d in data) and any(d.startswith("v|") for d in data)
    k = next(d for d in data if d.startswith("k|"))
    bot.handle_update(cb(2, OWNER, k))
    assert api.answered == ["cb2"] and bot.tasks.list(limit=1)[0].kind == "think"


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


def test_command_menu_is_arabic_with_latin_names():
    assert all(c[0].isascii() and c[0].islower() for c in ui.COMMANDS_AR)
    assert any("فكّر" in c[1] for c in ui.COMMANDS_AR)
