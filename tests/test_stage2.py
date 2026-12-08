"""Owner's spec, stage 2: commands with approval inside one work folder, background workers with /stop, and
capabilities generated from the switched-on features."""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

from calibrated_assistant import capabilities, commands as cm
from calibrated_assistant import tasks as tm

PY = sys.executable


# ------------------------------------------------------------------ 1. commands: classification

@pytest.mark.parametrize("cmd,kind", [
    ("ls", "read"), ("dir", "read"), ("cat notes.txt", "read"), ("type notes.txt", "read"), ("head -n 3 a.txt", "read"),
    ("grep agent notes.txt", "read"), ("git status", "read"), ("git log -3", "read"), ("python --version", "read"),
    ("pip list", "read"),
    ("rm notes.txt", "approval"), ("del notes.txt", "approval"), ("pip install requests", "approval"),
    ("git push", "approval"), ("git commit -m x", "approval"), ("curl example.com", "approval"),
    ("mkdir new", "approval"), ("python script.py", "approval"), ("format", "approval"),
    ("ls | rm x", "refused"), ("cat a > b", "refused"), ("echo $(whoami)", "refused"), ("ls; rm x", "refused"),
    ("cat ../secret.txt", "refused"), ("cat C:\\Windows\\win.ini", "refused"), ("cat /etc/passwd", "refused"),
    ("cat ~/x", "refused"), ("rm ../../x", "refused"), ("echo gsk_abcdefghijklmnopqrstuvwxyz1", "refused"),
    ("", "refused"),
])
def test_every_command_is_read_approval_or_refused(cmd, kind, tmp_path):
    assert cm.plan(cmd, tmp_path).kind == kind


def test_a_path_outside_the_folder_is_refused_even_for_an_approval_command(tmp_path):
    p = cm.plan("rm ../outside.txt", tmp_path)
    assert p.kind == "refused" and "outside" in p.reason


# ------------------------------------------------------------------ 1. commands: running

@pytest.fixture
def runner(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "notes.txt").write_text("agent one\nmemory two\nagent three\n")
    return cm.Runner(work, tmp_path / "cmd.log.jsonl", timeout=5)


def _log(r):
    return [json.loads(x) for x in r.log_path.read_text().splitlines()]


def test_read_only_runs_at_once_and_is_logged(runner):
    p, pend, res = runner.request("grep agent notes.txt", requested_by="owner_telegram")
    assert pend is None and res.ok and res.output.count("agent") == 2
    p, pend, res = runner.request("ls", requested_by="owner_telegram")
    assert "notes.txt" in res.output
    assert [x["decision"] for x in _log(runner)] == ["auto_read_only", "auto_read_only"]
    assert _log(runner)[0]["requested_by"] == "owner_telegram"


def test_anything_else_waits_for_the_owners_click_and_runs_exactly_that(runner):
    code = "print(open('made.txt','w').write('x') and 'done')"
    p, pend, res = runner.request(f'{PY} -c "{code}"', requested_by="othman_task")
    assert res is None and pend is not None and not (runner.work / "made.txt").exists()
    for by, clicked in (("scheduler", True), ("othman", True), ("owner_telegram_click", False)):
        runner.pending[pend.id] = pend                   # put it back after each refused try
        _, res, status = runner.decide(pend.id, approve=True, by=by, owner_clicked=clicked)
        assert status == "denied" and res is None and not (runner.work / "made.txt").exists()
    runner.pending[pend.id] = pend
    _, res, status = runner.decide(pend.id, approve=True, by="owner_telegram_click", owner_clicked=True)
    assert status == "approved" and res.ok and "done" in res.output and (runner.work / "made.txt").exists()
    assert runner.decide(pend.id, approve=True, by="owner_telegram_click", owner_clicked=True)[2] == "unknown"
    decisions = [x["decision"] for x in _log(runner)]
    assert decisions[0] == "waiting_for_owner" and decisions[-1] == "approved" and decisions.count("denied_not_owner") == 3


def test_rejected_and_expired_requests_never_run(tmp_path):
    work = tmp_path / "w"
    work.mkdir()
    now = [0.0]
    r = cm.Runner(work, tmp_path / "l.jsonl", clock=lambda: now[0])
    _, pend, _ = r.request(f'{PY} -c "open(\'a\',\'w\')"', requested_by="owner_telegram")
    assert r.decide(pend.id, approve=False, by="owner_telegram_click", owner_clicked=True)[2] == "rejected"
    _, pend, _ = r.request(f'{PY} -c "open(\'b\',\'w\')"', requested_by="owner_telegram")
    now[0] = cm.APPROVAL_TTL + 1
    assert r.decide(pend.id, approve=True, by="owner_telegram_click", owner_clicked=True)[2] == "expired"
    assert not (work / "a").exists() and not (work / "b").exists()


def _approve(r, text):
    _, pend, _ = r.request(text, requested_by="owner_telegram")
    return r.decide(pend.id, approve=True, by="owner_telegram_click", owner_clicked=True)[1]


def test_time_limit_output_cap_redaction_and_no_secrets_in_the_childs_environment(runner, monkeypatch):
    runner.timeout = 1
    res = _approve(runner, f'{PY} -c "__import__(\'time\').sleep(5)"')
    assert res.timed_out and not res.ok
    runner.timeout = 10
    res = _approve(runner, f'{PY} -c "print(\'x\' * 20000)"')
    assert res.truncated and len(res.output) <= cm.MAX_OUTPUT
    res = _approve(runner, f'{PY} -c "print(\'gs\' + \'k_\' + \'a\' * 30)"')
    assert "gsk_" not in res.output and "redacted" in res.output
    monkeypatch.setenv("GROQ_API_KEY", "gsk_" + "b" * 30)
    monkeypatch.setenv("OTHMAN_TELEGRAM_BOT_TOKEN", "123456789:" + "c" * 35)
    res = _approve(runner, f'{PY} -c "print(sorted(__import__(\'os\').environ))"')
    assert "GROQ_API_KEY" not in res.output and "TELEGRAM" not in res.output


def test_kill_all_stops_a_running_command_at_once(runner):
    runner.timeout = 30
    out = {}
    _, pend, _ = runner.request(f'{PY} -c "__import__(\'time\').sleep(20)"', requested_by="owner_telegram")
    th = threading.Thread(target=lambda: out.update(r=runner.decide(pend.id, approve=True, by="owner_telegram_click",
                                                                  owner_clicked=True)[1]))
    th.start()
    for _ in range(50):
        if runner.running():
            break
        time.sleep(0.05)
    t0 = time.monotonic()
    assert len(runner.kill_all()) == 1
    th.join(10)
    assert time.monotonic() - t0 < 5 and not out["r"].ok


# ------------------------------------------------------------------ 1. commands from Telegram

class SyncThread:
    def __init__(self, target=None, **kw):
        self.target = target

    def start(self):
        self.target()


def _bot(tmp_path, monkeypatch, *, commands_on=True):
    monkeypatch.setenv("OTHMAN_DATA_DIR", str(tmp_path / "data"))
    from calibrated_assistant import telegram_bot
    from test_telegram import OWNER, make_bot, upd
    monkeypatch.setattr(telegram_bot.threading, "Thread", SyncThread)
    bot, api, model = make_bot(tmp_path)
    if commands_on:
        work = tmp_path / "work"
        work.mkdir(exist_ok=True)
        (work / "a.txt").write_text("hello agent\n")
        bot.commands = cm.Runner(work, tmp_path / "cmd.jsonl")
    return bot, api, model, OWNER, upd


def test_telegram_cmd_read_runs_and_a_change_shows_the_full_command_with_two_buttons(tmp_path, monkeypatch):
    from test_buttons import cb
    bot, api, _, OWNER, upd = _bot(tmp_path, monkeypatch)
    bot.handle_update(upd(1, OWNER, "/cmd cat a.txt"))
    assert "✅ خلص" in api.texts()[-1] and "hello agent" in api.texts()[-1]
    bot.handle_update(upd(2, OWNER, "/cmd cat ../x"))
    assert "🚫" in api.texts()[-1] and "برّا مجلد العمل" in api.texts()[-1]
    text = f'{PY} -c "open(\'n.txt\',\'w\').write(\'1\')"'
    bot.handle_update(upd(3, OWNER, "/cmd " + text))
    assert text in api.texts()[-1] and "موافقتك" in api.texts()[-1]
    data = [b["callback_data"] for row in api.markups[-1]["inline_keyboard"] for b in row]
    assert data[0].startswith("a|") and data[1].startswith("r|")
    bot.handle_update(cb(4, OWNER, data[0]))
    assert "✅ خلص" in api.texts()[-1] and (bot.commands.work / "n.txt").exists()


def test_telegram_cmd_is_off_unless_switched_on(tmp_path, monkeypatch):
    bot, api, _, OWNER, upd = _bot(tmp_path, monkeypatch, commands_on=False)
    bot.handle_update(upd(1, OWNER, "/cmd ls"))
    assert "مطفي" in api.texts()[-1]


# ------------------------------------------------------------------ 2. workers and /stop

def test_stop_stops_every_worker_now_and_says_what_stopped_then_resume(tmp_path, monkeypatch):
    from calibrated_assistant.taskrun import TaskWorker
    bot, api, _, OWNER, upd = _bot(tmp_path, monkeypatch)
    store = tm.TaskStore(tmp_path / "t.sqlite3")
    w = TaskWorker(store, model=None, workers=2)
    a = store.add("research", "compare ReAct and Toolformer", lang="ar")
    b = store.add("research", "summarize MemGPT", lang="ar")
    c = store.add("research", "queued for later", lang="ar")
    store.claim_next("pc")
    store.claim_next("pc")
    bot.worker, bot.tasks = w, store
    bot.handle_update(upd(1, OWNER, "/stop"))
    out = api.texts()[-1]
    assert f"#{a.id}" in out and f"#{b.id}" in out and "/resume" in out
    assert store.get(a.id).status == store.get(b.id).status == "canceled"
    assert w.paused and w.tick() is False and store.get(c.id).status == "queued"   # nothing new starts
    bot.handle_update(upd(2, OWNER, "/resume"))
    assert not w.paused


def test_a_stopped_tasks_late_result_is_thrown_away(tmp_path):
    from calibrated_assistant.taskrun import TaskWorker
    store = tm.TaskStore(tmp_path / "t.sqlite3")
    sent = []
    w = TaskWorker(store, model=None, send=lambda t, text, voice: sent.append(text))
    t = store.add("research", "long job", lang="ar")
    running = store.claim_next("pc")

    def slow_dispatch(task, ctx):
        w.stop_all()                                   # the owner presses /stop while this runs
        return "a late answer", 0.9, {}
    w._dispatch = slow_dispatch
    w.run_task(running)
    final = store.get(t.id)
    assert final.status == "canceled" and final.result == "" and not sent


def test_at_most_two_workers():
    from calibrated_assistant.taskrun import TaskWorker
    assert TaskWorker(tm.TaskStore(":memory:"), model=None, workers=9).workers == 2


# ------------------------------------------------------------------ 3. capabilities generated from what is on

def test_capabilities_follow_the_switched_on_features(tmp_path, monkeypatch):
    from calibrated_assistant.notes import Notes
    monkeypatch.delenv("OTHMAN_COMMANDS", raising=False)
    monkeypatch.delenv("OTHMAN_SANDBOX", raising=False)
    bot, api, model, OWNER, upd = _bot(tmp_path, monkeypatch, commands_on=False)
    bot.notes = None
    on = {c.key for c in capabilities.detect(bot) if c.on}
    assert "memory" not in on and "commands" not in on and "sandbox" not in on and "workers" not in on
    bot.notes = Notes(tmp_path / "n.sqlite3")
    monkeypatch.setenv("OTHMAN_COMMANDS", "1")
    monkeypatch.setenv("OTHMAN_SANDBOX", "1")
    bot.commands = cm.Runner(tmp_path, tmp_path / "l.jsonl")
    on = {c.key for c in capabilities.detect(bot) if c.on}
    assert {"memory", "commands", "sandbox"} <= on


def test_what_can_you_do_answers_only_from_the_list_and_the_prompt_matches(tmp_path, monkeypatch):
    from calibrated_assistant.notes import Notes
    monkeypatch.delenv("OTHMAN_COMMANDS", raising=False)
    bot, api, model, OWNER, upd = _bot(tmp_path, monkeypatch, commands_on=False)
    bot.notes = Notes(tmp_path / "n.sqlite3")
    caps = capabilities.detect(bot)
    bot.handle_update(upd(1, OWNER, "شو بتقدر تعمل؟"))
    out = api.texts()[-1]
    assert out == capabilities.describe(caps, "ar") and not model.conversations       # no model involved
    on_part = out.split("\n\n")[0]
    for c in caps:
        assert (c.ar in on_part) == c.on, c.key                                      # never claims, never denies
    block = capabilities.prompt_block(caps)
    for c in caps:
        assert c.en in block.split("OFF:")[0 if c.on else 1]


def test_the_chat_model_gets_the_capability_list(tmp_path, monkeypatch):
    bot, api, model, OWNER, upd = _bot(tmp_path, monkeypatch, commands_on=False)
    seen = []
    orig = model.converse
    model.converse = lambda system, messages, **kw: (seen.append(system), orig(system, messages, **kw))[1]
    bot.handle_update(upd(1, OWNER, "مرحبا"))
    assert seen and "YOUR REAL CAPABILITIES RIGHT NOW" in seen[-1] and "OFF:" in seen[-1]


def test_the_library_summary_claims_no_fixed_abilities():
    from calibrated_assistant import friend
    for lang in ("ar", "en"):
        out = friend.about_me(None, None, None, lang)
        assert "أذكّرك" not in out and "remind" not in out.lower() and "بالخلفية" not in out
    assert friend.asks_abilities("شو بتقدر تعمل؟") and not friend.asks_abilities("ماذا تعرف")
