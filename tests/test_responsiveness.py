"""Polling never waits for the model: ordered handler thread, stuck-handler watchdog, busy (429) notice, late notice."""
import threading
import time

import pytest

from calibrated_assistant import telegram_bot as tb
from calibrated_assistant.retry import RetryableError
from tests.test_telegram import OWNER, FakeApi, FakeLlm, make_bot, upd


class SlowLlm(FakeLlm):
    def __init__(self, gate: threading.Event, **kw):
        super().__init__(**kw)
        self.gate = gate

    def complete_json(self, system, user, **kw):
        self.gate.wait(10)
        return super().complete_json(system, user, **kw)

    def converse(self, system, messages, **kw):
        self.gate.wait(10)
        return super().converse(system, messages, **kw)


def wait_for(cond, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_polling_continues_while_a_model_call_is_stuck(tmp_path):
    gate = threading.Event()
    bot, api, _ = make_bot(tmp_path, model=SlowLlm(gate, route={"kind": "chat", "lang": "ar", "statement": ""}))
    bot.threaded = True
    polls = []
    batches = [[upd(1, OWNER, "مرحباً عثمان علان بحكي")], [], [], []]

    def get_updates(offset, timeout=25):
        polls.append(offset)
        if not batches:
            raise StopIteration
        return batches.pop(0)
    api.get_updates = get_updates
    t = threading.Thread(target=lambda: pytest.raises(StopIteration, bot.run), daemon=True)
    t.start()
    assert wait_for(lambda: len(polls) >= 4)          # the poller kept polling while message 1 waits on the model
    assert api.texts() == [] or all("مرحباً" not in x for x in api.texts())
    gate.set()
    assert wait_for(lambda: any("أهلين، هاي Othman وأنا هون معك" in x for x in api.texts()))
    assert wait_for(lambda: bot.offsets.load() == 2)  # offset saved only after the update was handled
    assert polls[1] == 2                              # the poller's own offset moved on at once


def test_updates_are_handled_in_order(tmp_path):
    bot, api, _ = make_bot(tmp_path)
    bot.threaded = True
    seen = []
    bot.handle_update = lambda u: seen.append(u["update_id"])
    batches = [[upd(i, OWNER, "x") for i in (5, 6, 7)], [], []]
    api.get_updates = lambda offset, timeout=25: batches.pop(0) if batches else (_ for _ in ()).throw(StopIteration())
    t = threading.Thread(target=lambda: pytest.raises(StopIteration, bot.run), daemon=True)
    t.start()
    assert wait_for(lambda: seen == [5, 6, 7])
    assert wait_for(lambda: bot.offsets.load() == 8)


def test_stuck_handler_makes_the_watchdog_exit(tmp_path, monkeypatch):
    clock = [0.0]
    bot, api, _ = make_bot(tmp_path, clock=lambda: clock[0])
    bot.threaded = True
    bot._handler = threading.Thread(target=lambda: time.sleep(5), daemon=True)
    bot._handler.start()
    bot._busy_since = 0.0
    bot._check_handler()                      # fine: just started
    clock[0] = tb.HANDLER_STUCK + 1
    with pytest.raises(SystemExit) as e:
        bot._check_handler()
    assert e.value.code == 3


def test_dead_handler_thread_makes_the_watchdog_exit(tmp_path):
    bot, _, _ = make_bot(tmp_path)
    bot.threaded = True
    bot._handler = threading.Thread(target=lambda: None)
    bot._handler.start()
    bot._handler.join()
    with pytest.raises(SystemExit):
        bot._check_handler()


def test_busy_model_gets_a_short_arabic_note_and_one_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(tb, "BUSY_RETRY_AFTER", 0.05)

    class Busy(FakeLlm):
        calls = 0

        def converse(self, system, messages, **kw):
            Busy.calls += 1
            if Busy.calls == 1:
                raise RetryableError("HTTP 429")
            return "رجعت، هاد جوابي"

    bot, api, _ = make_bot(tmp_path, model=Busy(route={"kind": "chat", "lang": "ar", "statement": ""}))
    bot.threaded = True
    bot.handle_update(upd(1, OWNER, "مرحباً عثمان علان بحكي"))
    assert "مشغول هلأ، رح أرد بعد شوي" in api.texts()[-1]
    u = bot._inbox.get(timeout=2)                      # the single retry arrives later
    assert u["_retried"] is True
    bot.handle_update(u)
    assert "رجعت، هاد جوابي" in api.texts()[-1]


def test_slow_reply_gets_a_working_note(tmp_path, monkeypatch):
    monkeypatch.setattr(tb, "HANDLER_SLOW", 0.05)
    gate = threading.Event()
    bot, api, _ = make_bot(tmp_path, model=SlowLlm(gate, route={"kind": "chat", "lang": "ar", "statement": ""}))
    bot.threaded = True
    t = threading.Thread(target=lambda: bot.handle_update(upd(1, OWNER, "مرحباً عثمان علان بحكي")), daemon=True)
    t.start()
    assert wait_for(lambda: any("بفكر فيها وبرجعلك" in x for x in api.texts()))
    gate.set()
    t.join(5)
    assert any("أهلين، هاي Othman وأنا هون معك" in x for x in api.texts())


def test_late_message_gets_one_apology(tmp_path):
    bot, api, _ = make_bot(tmp_path)
    bot.threaded = True
    u = upd(1, OWNER, "/help")
    u["message"]["date"] = int(time.time()) - 900
    bot.handle_update(u)
    u2 = upd(2, OWNER, "/help")
    u2["message"]["date"] = int(time.time()) - 900
    bot.handle_update(u2)
    assert sum("كنت نايم" in x for x in api.texts()) == 1      # one short apology, not one per message
    bot._late_wall -= 3601                                        # an hour later the next late message gets another
    u3 = upd(3, OWNER, "/help")
    u3["message"]["date"] = int(time.time()) - 900
    bot.handle_update(u3)
    assert sum("كنت نايم" in x for x in api.texts()) == 2


def test_box_pause_is_logged_and_the_client_rebuilt(tmp_path, monkeypatch, caplog):
    bot, api, _ = make_bot(tmp_path)
    api.rebuilds = 0
    api.rebuild = lambda: setattr(api, "rebuilds", api.rebuilds + 1)
    wall = [1000.0]
    monkeypatch.setattr(tb.time, "time", lambda: wall[0])
    seq = iter([[], [], StopIteration()])

    def get_updates(offset, timeout=25):
        wall[0] += 400          # the box slept 400 s between two polls
        b = next(seq)
        if isinstance(b, Exception):
            raise b
        return b
    api.get_updates = get_updates
    with caplog.at_level("WARNING", logger="calibrated_assistant.telegram_bot"):
        with pytest.raises(StopIteration):
            bot.run()
    assert api.rebuilds >= 1
    assert any("box pause detected" in r.getMessage() for r in caplog.records)
