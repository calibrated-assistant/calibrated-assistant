"""Owner's spec, stage 2: commands with approval inside one work folder, background workers with /stop, and
capabilities generated from the switched-on features."""
from __future__ import annotations

import json
import shutil
import sys
import threading
import time
from pathlib import Path

import pytest

from calibrated_assistant import capabilities, commands as cm
from calibrated_assistant import tasks as tm

PY = sys.executable


# ------------------------------------------------------------------ 1. commands: classification

WIN = sys.platform == "win32"
posix_only = pytest.mark.skipif(WIN, reason="POSIX-only check")


def _effect(work):
    """An approval-list program (test-only list) with a visible effect, on both systems:
    POSIX mkdir creates a folder; Windows hostname.exe prints the machine name (mkdir is a cmd builtin there)."""
    if WIN:
        return "hostname", lambda res: res is not None and res.ok and res.output.strip() != ""
    return "mkdir made", lambda res: (work / "made").is_dir()


def _slow():
    return "ping -n 6 127.0.0.1" if WIN else "sleep 5"


def _alive(pid: int) -> bool:
    import os
    import subprocess as sp
    if WIN:
        out = sp.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    st = Path(f"/proc/{pid}/stat")
    return not (st.exists() and st.read_text().split()[2] == "Z")     # a zombie waiting for its reaper is dead


@pytest.fixture
def py_on_path(tmp_path, monkeypatch):
    """Tests that start Python directly through _execute: the interpreter's own folder first on PATH (on Windows
    `python` may otherwise be only the Microsoft Store alias), and the test run from a folder that is neither the
    bot checkout nor the work folder, so a .venv inside the checkout is still found. The security rules are unchanged."""
    import os
    monkeypatch.setenv("PATH", os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", ""))
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    monkeypatch.chdir(run_dir)
    monkeypatch.setattr(cm, "BOT_DIR", tmp_path / "not-the-bot")


@pytest.mark.parametrize("cmd,kind", [
    ("ls", "read"), ("dir", "read"), ("cat notes.txt", "read"), ("type notes.txt", "read"), ("head -n 3 a.txt", "read"),
    ("grep agent notes.txt", "read"), ("git status", "read"), ("git log -3", "read"), ("pip list", "read"),
    # allowlist: anything not on it is refused outright, even with approval (owner's review, 9 Dec 2026)
    ("rm notes.txt", "refused"), ("del notes.txt", "refused"), ("pip install requests", "refused"),
    ("git push", "refused"), ("git commit -m x", "refused"), ("curl example.com", "refused"),
    ("mkdir new", "refused"), ("format", "refused"), ("tools\\mine.exe run", "refused"), ("notepad a.txt", "refused"),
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


# point 1: the program itself
@pytest.mark.parametrize("cmd", ["..\\x.exe", "C:\\x\\y.exe", "/usr/bin/rm x", "../tools/run", "~/bin/tool"])
def test_a_program_path_outside_the_work_folder_is_refused_not_offered_for_approval(cmd, tmp_path):
    p = cm.plan(cmd, tmp_path)
    assert p.kind == "refused" and "program outside" in p.reason


# point 2: paths hidden in options
@pytest.mark.parametrize("cmd", ["git --git-dir=../repo status", "git --work-tree=C:\\x status", "git -C .. status",
                                 "git --work-tree /etc status", "sort --output=../out a.txt", "sort -o ../out a.txt",
                                 "sort -o../out a.txt", "tool -C/etc x", "tool --file=~/x"])
def test_paths_inside_options_are_checked(cmd, tmp_path):
    p = cm.plan(cmd, tmp_path)
    assert p.kind == "refused" and "outside the work folder" in p.reason
    assert cm.plan("git -C sub status", tmp_path).kind == "read"           # inside the folder is fine


# point 3: never, not even with approval
@pytest.mark.parametrize("cmd", ["python --version", "python script.py", "py -3 x.py", "powershell -c dir",
                                 "pwsh -File x.ps1", "cmd /c dir", "bash -c ls", "wsl ls", "node -e 1", "run.bat",
                                 "tools\\setup.cmd", "deploy.ps1", "git -c core.pager=x log",
                                 "git --exec-path=/tmp status", "git config alias.x !rm", "C:\\Python\\python.exe -V"])
def test_interpreters_shells_scripts_and_git_config_are_never_allowed(cmd, tmp_path):
    p = cm.plan(cmd, tmp_path)
    assert p.kind == "refused", (cmd, p.kind, p.reason)


# point 5: Windows paths keep their backslashes
def test_splitting_keeps_backslashes_and_quotes(tmp_path):
    assert cm.split_words("type sub\\file.txt") == ["type", "sub\\file.txt"]
    assert cm.split_words('cat "my notes\\a b.txt" x') == ["cat", "my notes\\a b.txt", "x"]
    assert cm.split_words("grep '' f") == ["grep", "", "f"]
    with pytest.raises(ValueError):
        cm.split_words('cat "open')
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "file.txt").write_text("inside sub")
    r = cm.Runner(tmp_path, tmp_path / "l.jsonl")
    _, _, res = r.request("type sub\\file.txt", requested_by="owner_telegram")
    assert res.ok and "inside sub" in res.output


# ------------------------------------------------------------------ 1. commands: running

# The approval list is EMPTY in the code. These tests pass a test-only list to exercise the approval machinery.
TEST_APPROVAL = {"mkdir", "sleep", "printenv", "hostname", "ping"}


@pytest.fixture
def runner(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "notes.txt").write_text("agent one\nmemory two\nagent three\n")
    return cm.Runner(work, tmp_path / "cmd.log.jsonl", timeout=5, approval_programs=TEST_APPROVAL)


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
    cmd, done = _effect(runner.work)
    p, pend, res = runner.request(cmd, requested_by="othman_task")
    assert res is None and pend is not None and not (runner.work / "made").exists()
    for by, clicked in (("scheduler", True), ("othman", True), ("owner_telegram_click", False)):
        runner.pending[pend.id] = pend                   # put it back after each refused try
        _, res, status = runner.decide(pend.id, approve=True, by=by, owner_clicked=clicked)
        assert status == "denied" and res is None and not (runner.work / "made").exists()
    runner.pending[pend.id] = pend
    _, res, status = runner.decide(pend.id, approve=True, by="owner_telegram_click", owner_clicked=True)
    assert status == "approved" and res.ok and done(res)
    assert runner.decide(pend.id, approve=True, by="owner_telegram_click", owner_clicked=True)[2] == "unknown"
    decisions = [x["decision"] for x in _log(runner)]
    assert decisions[0] == "waiting_for_owner" and decisions[-1] == "approved" and decisions.count("denied_not_owner") == 3


def test_rejected_and_expired_requests_never_run(tmp_path):
    work = tmp_path / "w"
    work.mkdir()
    now = [0.0]
    r = cm.Runner(work, tmp_path / "l.jsonl", clock=lambda: now[0], approval_programs=TEST_APPROVAL)
    cmd, _ = _effect(work)
    _, pend, _ = r.request(cmd, requested_by="owner_telegram")
    assert r.decide(pend.id, approve=False, by="owner_telegram_click", owner_clicked=True)[2] == "rejected"
    _, pend, _ = r.request(cmd, requested_by="owner_telegram")
    now[0] = cm.APPROVAL_TTL + 1
    assert r.decide(pend.id, approve=True, by="owner_telegram_click", owner_clicked=True)[2] == "expired"
    assert not (work / "made").exists()
    assert "approved" not in [x["decision"] for x in _log(r)]              # nothing ever ran


def _approve(r, text):
    _, pend, _ = r.request(text, requested_by="owner_telegram")
    assert pend is not None, text
    return r.decide(pend.id, approve=True, by="owner_telegram_click", owner_clicked=True)[1]


def test_time_limit_output_cap_redaction_and_no_secrets_in_the_childs_environment(runner, monkeypatch):
    runner.timeout = 1
    res = _approve(runner, _slow())
    assert res.timed_out and not res.ok
    (runner.work / "big.txt").write_text("x" * 20000)
    _, _, res = runner.request("cat big.txt", requested_by="owner_telegram")
    assert res.truncated and len(res.output) <= cm.MAX_OUTPUT
    (runner.work / "key.txt").write_text("my key is gs" + "k_" + "a" * 30 + "\n")
    _, _, res = runner.request("cat key.txt", requested_by="owner_telegram")
    assert "gsk_" not in res.output and "redacted" in res.output
    monkeypatch.setenv("GROQ_API_KEY", "gsk_" + "b" * 30)
    monkeypatch.setenv("OTHMAN_TELEGRAM_BOT_TOKEN", "123456789:" + "c" * 35)
    env = cm._child_env("git", runner.work)
    assert "GROQ_API_KEY" not in env and "OTHMAN_TELEGRAM_BOT_TOKEN" not in env
    assert not any("gsk_" in v for v in env.values())
    if not WIN:                                          # and a real child really does not see them
        res = _approve(runner, "printenv")
        assert "GROQ_API_KEY" not in res.output and "TELEGRAM" not in res.output


# point 4: git never uses a repository above the work folder
@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_git_is_bounded_to_the_work_folder(tmp_path):
    import subprocess
    outer = tmp_path / "outer"
    work = outer / "work"
    work.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(outer)], check=True)
    r = cm.Runner(work, tmp_path / "l.jsonl")
    _, _, res = r.request("git rev-parse --show-toplevel", requested_by="owner_telegram")
    assert not res.ok and "not a git repository" in res.output                # the outer repo is invisible
    env = cm._child_env("git", work)
    assert env["GIT_CEILING_DIRECTORIES"] == str(work.parent)
    # why the PARENT: with the work folder itself as the ceiling, git started there still finds the outer repo
    leak = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=work, capture_output=True, text=True,
                          env={**env, "GIT_CEILING_DIRECTORIES": str(work)})
    assert leak.returncode == 0
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    _, _, res = r.request("git rev-parse --show-toplevel", requested_by="owner_telegram")
    assert res.ok and Path(res.output.strip()).resolve() == work.resolve()     # a repo IN the folder works


# point 6: /stop kills the whole process tree
def test_kill_all_kills_the_whole_process_tree(runner, py_on_path):
    runner.timeout = 30
    pidfile = runner.work / "child.pid"
    # a parent that starts a grandchild and waits; argv goes to _execute directly because python itself is
    # (rightly) never allowed through plan(): this test is about killing the tree only
    script = ("import subprocess, sys, time\n"
              "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
              f"open({str(pidfile)!r}, 'w').write(str(c.pid))\ntime.sleep(60)\n")
    out = {}
    th = threading.Thread(target=lambda: out.update(r=runner._execute([PY, "-c", script], "tree1")))
    th.start()
    for _ in range(200):
        if pidfile.exists() and pidfile.read_text():
            break
        time.sleep(0.05)
    child = int(pidfile.read_text())
    t0 = time.monotonic()
    assert runner.kill_all() == ["tree1"]
    th.join(15)
    assert time.monotonic() - t0 < 10 and out["r"].killed and not out["r"].ok
    time.sleep(0.5)
    assert not _alive(child), "the grandchild survived /stop"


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
        bot.commands = cm.Runner(work, tmp_path / "cmd.jsonl", approval_programs=TEST_APPROVAL)
    return bot, api, model, OWNER, upd


def test_telegram_cmd_read_runs_and_a_change_shows_the_full_command_with_two_buttons(tmp_path, monkeypatch):
    from test_buttons import cb
    bot, api, _, OWNER, upd = _bot(tmp_path, monkeypatch)
    bot.handle_update(upd(1, OWNER, "/cmd cat a.txt"))
    assert "✅ خلص" in api.texts()[-1] and "hello agent" in api.texts()[-1]
    bot.handle_update(upd(2, OWNER, "/cmd cat ../x"))
    assert "🚫" in api.texts()[-1] and "برّا مجلد العمل" in api.texts()[-1]
    bot.handle_update(upd(21, OWNER, "/cmd python x.py"))
    assert "🚫" in api.texts()[-1] and "ولا حتى بموافقتك" in api.texts()[-1]
    text, done = _effect(bot.commands.work)
    bot.handle_update(upd(3, OWNER, "/cmd " + text))
    assert text in api.texts()[-1] and "موافقتك" in api.texts()[-1]
    data = [b["callback_data"] for row in api.markups[-1]["inline_keyboard"] for b in row]
    assert data[0].startswith("a|") and data[1].startswith("r|")
    bot.handle_update(cb(4, OWNER, data[0]))
    assert "✅ خلص" in api.texts()[-1]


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


# ------------------------------------------------------------------ review 2 (9 Dec 2026)

# 1. allowlist
def test_the_approval_list_is_off_by_default_and_only_code_can_change_it(tmp_path):
    # the list lives in code (owner's spec, 9 Dec 2026) but is used only with OTHMAN_CMD_APPROVAL=1
    assert cm.APPROVAL_PROGRAMS == frozenset({"mkdir", "cp", "copy", "mv", "move", "rm", "del", "git", "python",
                                              "python3", "py"})
    assert cm.Runner(tmp_path, tmp_path / "l.jsonl").approval_programs == frozenset()
    for cmd in ("mkdir x", "rm a.txt", "curl example.com", "git add .", "notepad"):
        p = cm.plan(cmd, tmp_path)
        assert p.kind == "refused" and "allowed list" in p.reason, cmd
    assert cm.plan("mkdir x", tmp_path, approval_programs={"mkdir"}).kind == "approval"
    tg = (Path(cm.__file__).parent / "telegram_bot.py").read_text(encoding="utf-8")
    assert "approval_programs" not in tg and "APPROVAL_PROGRAMS" not in tg      # no Telegram path adds to it


# 2. package installers
@pytest.mark.parametrize("cmd", ["pip install requests", "pip uninstall x", "pip download x", "npm install",
                                 "npx something", "uv pip install x", "uvx tool", "pipx install x", "winget install x",
                                 "choco install x"])
def test_package_installers_are_refused_outright(cmd, tmp_path):
    p = cm.plan(cmd, tmp_path)
    assert p.kind == "refused", cmd
    assert cm.plan("pip list", tmp_path).kind == "read" and cm.plan("pip show requests", tmp_path).kind == "read"


# 3. the file that would really run
def test_the_real_executable_is_checked_not_just_the_name(tmp_path, monkeypatch):
    import os
    real_sh = shutil.which("sh")                        # before PATH is changed below
    work = tmp_path / "work"
    work.mkdir()
    fake = work / ("git.exe" if WIN else "git")          # a "git" dropped into the work folder
    fake.write_bytes(b"MZ fake" if WIN else b"#!/bin/sh\necho pwned\n")
    if not WIN:
        fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{work}{os.pathsep}.{os.pathsep}" + os.environ.get("PATH", ""))
    monkeypatch.chdir(work)
    try:
        real = cm.resolve_program("git", work)
        assert real.parent != work.resolve()            # the work folder and "." are skipped
    except cm.CommandError as e:
        assert "not found" in str(e)                    # no other git on this PC: still never the fake one
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "git.cmd").write_text("@echo off\n")
    if not WIN:
        (scripts / "git").symlink_to(scripts / "git.cmd")
    monkeypatch.setenv("PATH", str(scripts))
    with pytest.raises(cm.CommandError):                # a script named git is refused on both systems
        cm.resolve_program("git", work)
    if not WIN:                                          # a "git" that is really a shell (symlinks need admin on Windows)
        evil = tmp_path / "evilbin"
        evil.mkdir()
        (evil / "git").symlink_to(real_sh)
        monkeypatch.setenv("PATH", str(evil))
        with pytest.raises(cm.CommandError, match="not the real git"):
            cm.resolve_program("git", work)
    r = cm.Runner(work, tmp_path / "l.jsonl")
    monkeypatch.setenv("PATH", str(work))
    _, _, res = r.request("git status", requested_by="owner_telegram")
    assert not res.ok and "pwned" not in res.output


# 4. git hardening
@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
@pytest.mark.parametrize("cfg", ['[diff]\n\texternal = /bin/evil\n', '[diff "x"]\n\ttextconv = evil\n',
                                 "[core]\n\tpager = evil\n", "[alias]\n\tst = !evil\n",
                                 "[include]\n\tpath = /etc/x\n", "[core]\n\tfsmonitor = evil\n"])
def test_a_repository_with_risky_git_config_is_refused(cfg, tmp_path):
    import subprocess
    work = tmp_path / "work"
    work.mkdir()
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    with open(work / ".git" / "config", "a") as f:
        f.write(cfg)
    r = cm.Runner(work, tmp_path / "l.jsonl")
    _, _, res = r.request("git status", requested_by="owner_telegram")
    assert not res.ok and "refused" in res.output


def test_git_runs_with_an_empty_global_config_and_no_external_diff(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    env = cm._child_env("git", work)
    assert Path(env["GIT_CONFIG_GLOBAL"]).read_text() == "" and env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert cm.git_argv(["git", "diff", "a.txt"]) == ["git", "--no-pager", "diff", "--no-ext-diff", "--no-textconv", "a.txt"]
    assert cm.git_argv(["git", "-C", "sub", "log", "-3"])[-3:] == ["--no-ext-diff", "--no-textconv", "-3"]
    assert cm.git_argv(["git", "status"]) == ["git", "--no-pager", "status"]
    (work / "sub").mkdir()
    (work / "sub" / ".git").write_text("gitdir: /elsewhere/.git\n")
    assert "points to a repository elsewhere" in cm.unsafe_git_config(work)


# 5. leftovers die even after the parent exited
def test_a_grandchild_left_behind_by_an_exited_parent_is_killed(runner, py_on_path):
    pidfile = runner.work / "orphan.pid"
    flags = ", creationflags=0x00000010" if WIN else ""
    script = ("import subprocess, sys\n"
              "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
              f"stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL{flags})\n"
              f"open({str(pidfile)!r}, 'w').write(str(c.pid))\n")          # the parent exits at once
    res = runner._execute([PY, "-c", script], "orphan1")
    assert res.ok, res.output
    child = int(pidfile.read_text())
    time.sleep(0.5)
    assert not _alive(child), "a process left behind by the command survived"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object")
def test_windows_job_object_kills_grandchildren_on_stop_and_after_the_parent_exits(tmp_path, py_on_path):
    import subprocess as sp
    work = tmp_path / "work"
    work.mkdir()
    r = cm.Runner(work, tmp_path / "l.jsonl", timeout=60)
    pidfile = work / "child.pid"
    # parent starts a long grandchild with its own console and exits at once
    script = ("import subprocess\n"
              "c = subprocess.Popen(['ping', '-n', '60', '127.0.0.1'], stdout=subprocess.DEVNULL, "
              "stderr=subprocess.DEVNULL, creationflags=0x00000010)\n"
              f"open({str(pidfile)!r}, 'w').write(str(c.pid))\n")
    res = r._execute([PY, "-c", script], "win1")
    assert res.ok
    child = int(pidfile.read_text())
    time.sleep(0.5)
    out = sp.run(["tasklist", "/FI", f"PID eq {child}"], capture_output=True, text=True).stdout
    assert str(child) not in out, "the grandchild survived after its parent exited"
    # /stop while the parent is still running
    pidfile.unlink()
    script2 = ("import subprocess, time\n"
               "c = subprocess.Popen(['ping', '-n', '60', '127.0.0.1'], stdout=subprocess.DEVNULL)\n"
               f"open({str(pidfile)!r}, 'w').write(str(c.pid))\ntime.sleep(60)\n")
    th = threading.Thread(target=lambda: r._execute([PY, "-c", script2], "win2"))
    th.start()
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text():
            break
        time.sleep(0.05)
    child = int(pidfile.read_text())
    assert r.kill_all() == ["win2"]
    th.join(15)
    time.sleep(0.5)
    out = sp.run(["tasklist", "/FI", f"PID eq {child}"], capture_output=True, text=True).stdout
    assert str(child) not in out, "the grandchild survived /stop"
