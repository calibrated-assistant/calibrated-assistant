"""/cmd commands that change things, only after the owner's click (owner's spec, 9 Dec 2026). Offline."""
import json
import shutil
import subprocess
import sys

import pytest

from calibrated_assistant import commands as cm

OWNER_CLICK = {"by": "owner_telegram_click", "owner_clicked": True}


@pytest.fixture
def work(tmp_path):
    w = tmp_path / "work"
    w.mkdir()
    (w / "a.txt").write_text("hello\n")
    return w


@pytest.fixture
def runner(work, tmp_path):
    return cm.Runner(work, tmp_path / "cmd.jsonl", timeout=20, approval_programs=cm.APPROVAL_PROGRAMS)


def ask(r, text, by="owner_telegram"):
    p, pend, res = r.request(text, requested_by=by)
    assert pend is not None, (text, p.kind, p.reason)
    return pend


def approve(r, text):
    pend = ask(r, text)
    _, res, status = r.decide(pend.id, approve=True, **OWNER_CLICK)
    assert status == "approved", (text, status)
    return res


def log(r):
    return [json.loads(x) for x in r.log_path.read_text(encoding="utf-8").splitlines()]


# ---------------------------------------------------------------- the flag

def test_flag_off_keeps_the_old_read_only_behaviour(tmp_path, work):
    env = {"OTHMAN_WORK_DIR": str(work), "OTHMAN_DATA_DIR": str(tmp_path / "data")}
    assert not cm.approval_enabled(env)
    r = cm.default_runner(env)
    for text in ("mkdir x", "rm a.txt", "cp a.txt b.txt", "git add a.txt", "git commit -m x", "python s.py",
                 "git branch newbranch"):
        p, pend, res = r.request(text, requested_by="owner_telegram")
        assert p.kind == "refused" and pend is None and res is None, text
    _, _, res = r.request("cat a.txt", requested_by="owner_telegram")
    assert res.ok and "hello" in res.output
    assert cm.default_runner({**env, "OTHMAN_CMD_APPROVAL": "1"}).approvals_on()


# ---------------------------------------------------------------- who can approve

def test_only_the_owners_click_counts(runner, work):
    pend = ask(runner, "mkdir made")
    for by, clicked in (("othman", True), ("scheduler", True), ("model", True), ("owner_telegram_click", False)):
        runner.pending[pend.id] = pend
        assert runner.decide(pend.id, approve=True, by=by, owner_clicked=clicked)[2] == "denied"
    assert not (work / "made").exists()


def test_a_stranger_cannot_make_or_approve_a_request(tmp_path, work, monkeypatch):
    from calibrated_assistant import telegram_bot
    from test_buttons import cb
    from test_stage2 import SyncThread
    from test_telegram import OWNER, make_bot, upd
    monkeypatch.setattr(telegram_bot.threading, "Thread", SyncThread)
    bot, api, _ = make_bot(tmp_path)
    bot.commands = cm.Runner(work, tmp_path / "cmd.jsonl", approval_programs=cm.APPROVAL_PROGRAMS)
    stranger = {"id": 999, "first_name": "X", "is_bot": False}
    bot.handle_update(upd(1, stranger, "/cmd mkdir evil"))
    assert bot.commands.pending == {} and not (work / "evil").exists()
    bot.handle_update(upd(2, OWNER, "/cmd mkdir good"))
    (nonce,) = bot.commands.pending
    assert json.dumps(["mkdir", "good"]) in api.texts()[-1] and str(work) in api.texts()[-1]
    bot.handle_update(cb(3, stranger, f"a|{nonce}"))                # a stranger's click does nothing
    assert nonce in bot.commands.pending and not (work / "good").exists()
    bot.handle_update(cb(4, OWNER, f"a|{nonce}"))
    assert (work / "good").is_dir() and "✅ خلص" in api.texts()[-1]


# ---------------------------------------------------------------- the nonce

def test_nonce_expires_after_5_minutes_and_is_used_once(work, tmp_path):
    now = [0.0]
    r = cm.Runner(work, tmp_path / "l.jsonl", clock=lambda: now[0], approval_programs=cm.APPROVAL_PROGRAMS)
    assert cm.APPROVAL_TTL == 300
    pend = ask(r, "mkdir late")
    assert len(pend.id) == 16
    now[0] = cm.APPROVAL_TTL + 1
    assert r.decide(pend.id, approve=True, **OWNER_CLICK)[2] == "expired"
    assert not (work / "late").exists()
    pend = ask(r, "mkdir once")
    assert r.decide(pend.id, approve=True, **OWNER_CLICK)[2] == "approved"
    (work / "once").rmdir()
    assert r.decide(pend.id, approve=True, **OWNER_CLICK)[2] == "unknown"      # no reuse
    assert not (work / "once").exists()


def test_a_command_changed_after_the_request_is_refused(runner, work):
    pend = ask(runner, "mkdir shown")
    pend.argv[1] = "other"                                       # tampered after the owner saw it
    assert runner.decide(pend.id, approve=True, **OWNER_CLICK)[2] == "changed"
    assert not (work / "other").exists() and not (work / "shown").exists()
    assert log(runner)[-1]["decision"] == "refused_changed"


def test_a_script_changed_after_the_request_is_refused(runner, work):
    (work / "s.py").write_text("print('shown')\n")
    pend = ask(runner, "python s.py")
    (work / "s.py").write_text("print('swapped')\n")
    assert runner.decide(pend.id, approve=True, **OWNER_CLICK)[2] == "changed"


# ---------------------------------------------------------------- never, not even with approval

@pytest.mark.parametrize("text", [
    "mkdir ../outside", "mkdir C:\\evil", "mkdir /tmp/evil", "rm ../a.txt", "rm -r ..", "rm -r .", "del ~/x",
    "cp a.txt ../b.txt", "cp ../../etc/passwd a2", "mv a.txt C:\\b.txt", "mv . moved", "python ../s.py",
    "python C:\\s.py", "git add ../x", "git -C .. add x"])
def test_paths_outside_the_work_folder_are_refused_even_with_approval(runner, text):
    assert runner.request(text, requested_by="owner_telegram")[0].kind == "refused", text


def test_a_link_out_of_the_work_folder_is_refused(runner, work, tmp_path):
    (tmp_path / "secret.txt").write_text("s")
    try:
        (work / "link.txt").symlink_to(tmp_path / "secret.txt")
    except OSError:
        pytest.skip("symlinks need privileges here")
    for text in ("rm link.txt", "cp link.txt b.txt", "mv link.txt b.txt"):
        assert runner.request(text, requested_by="owner_telegram")[0].kind == "refused", text


@pytest.mark.parametrize("text", [
    "git push", "git push origin main", "git fetch", "git pull", "git clone x", "git remote add o x",
    "git config user.name x", "git -c core.pager=x add a.txt", "git submodule update", "git ls-remote",
    "git commit -S -m x", "git checkout --recurse-submodules main", "pip install x", "uv pip install x",
    "npm install", "winget install x", "choco install x", "curl https://x", "wget https://x",
    "Invoke-WebRequest https://x", "powershell -c dir", "pwsh x.ps1", "cmd /c dir", "bash -c ls", "python -c 1",
    "python -m http.server", "py -3 s.py", "node -e 1", "run.bat", "rm *.txt", "del /q a.txt", "git commit"])
def test_network_installers_shells_and_options_are_always_refused(runner, work, text):
    (work / "s.py").write_text("print(1)\n")
    assert runner.request(text, requested_by="owner_telegram")[0].kind == "refused", text


def test_risky_repo_config_is_refused(runner, work):
    (work / "repo" / ".git").mkdir(parents=True)
    (work / "repo" / ".git" / "config").write_text('[filter "x"]\n\tclean = evil\n')
    assert cm.unsafe_git_config(work)
    (work / "repo" / ".git" / "config").write_text('[gpg]\n\tprogram = evil\n')
    assert cm.unsafe_git_config(work)


# ---------------------------------------------------------------- model / read text: never on its own

def test_commands_from_the_model_or_read_text_always_wait(runner, work):
    for by in ("model", "text:book", "text:page"):
        p, pend, res = runner.request("cat a.txt", requested_by=by)         # even read-only
        assert res is None and pend is not None, by
        p, pend, res = runner.request("mkdir m", requested_by=by)
        assert res is None and pend is not None and not (work / "m").exists()


def test_propose_command_goes_to_the_owner_only(tmp_path, work, monkeypatch):
    from calibrated_assistant import telegram_bot
    from test_stage2 import SyncThread
    from test_telegram import OWNER, make_bot, upd
    monkeypatch.setattr(telegram_bot.threading, "Thread", SyncThread)
    bot, api, _ = make_bot(tmp_path)
    bot.commands = cm.Runner(work, tmp_path / "cmd.jsonl", approval_programs=cm.APPROVAL_PROGRAMS)
    real_load = bot.owners.load
    bot.owners.load = lambda: None
    assert bot.propose_command("mkdir x", origin="model") == "off"             # nobody paired: nobody to ask
    bot.owners.load = real_load
    assert bot.propose_command("mkdir from_model", origin="model") == "waiting"
    assert api.sent[-1][0] == OWNER["id"] and "مش منك" in api.texts()[-1]
    assert not (work / "from_model").exists()
    assert bot.propose_command("git push", origin="model") == "refused"


# ---------------------------------------------------------------- what runs, after the click

def test_file_operations_inside_the_work_folder(runner, work):
    assert approve(runner, "mkdir -p d/e").ok and (work / "d" / "e").is_dir()
    assert approve(runner, "cp a.txt d/b.txt").ok and (work / "d" / "b.txt").read_text() == "hello\n"
    assert approve(runner, "copy a.txt c.txt").ok
    assert approve(runner, "mv c.txt d").ok and (work / "d" / "c.txt").exists()
    assert approve(runner, "cp -r d d2").ok and (work / "d2" / "e").is_dir()
    assert not approve(runner, "rm d2").ok and (work / "d2").exists()            # a folder needs -r
    assert approve(runner, "rm -r d2").ok and not (work / "d2").exists()
    assert approve(runner, "del d/b.txt").ok and not (work / "d" / "b.txt").exists()
    assert work.is_dir()


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_local_git_after_approval(runner, work):
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=work, check=True)
    assert runner.request("git branch", requested_by="owner_telegram")[0].kind == "read"
    assert runner.request("git branch feature", requested_by="owner_telegram")[0].kind == "approval"
    assert approve(runner, "git add a.txt").ok
    res = approve(runner, 'git commit -m "first commit"')
    assert res.ok, res.output
    out = subprocess.run(["git", "log", "--format=%an"], cwd=work, capture_output=True, text=True).stdout
    assert "Othman (approved by owner)" in out
    assert approve(runner, "git switch -c feature").ok
    (work / "a.txt").write_text("changed\n")
    assert approve(runner, "git stash").ok and (work / "a.txt").read_text() == "hello\n"
    assert approve(runner, "git checkout main").ok


def test_python_runs_one_script_with_the_same_limits(runner, work):
    (work / "s.py").write_text("import os, sys\nprint('ran', sys.flags.ignore_environment)\n"
                               "print('KEY' if os.environ.get('GROQ_API_KEY') else 'no key')\n")
    res = approve(runner, "python s.py")
    if res.exit_code == 127:
        pytest.skip(res.output)
    assert res.ok and "ran 1" in res.output and "no key" in res.output
    (work / "slow.py").write_text("import time\ntime.sleep(30)\n")
    runner.timeout = 1
    assert approve(runner, "python slow.py").timed_out


# ---------------------------------------------------------------- audit log

def test_every_request_is_logged_without_secrets(runner, work, tmp_path):
    approve(runner, "mkdir logged")
    pend = ask(runner, "mkdir rejected")
    runner.decide(pend.id, approve=False, **OWNER_CLICK)
    runner.request("git push", requested_by="owner_telegram")
    runner.request("cat gs" + "k_" + "a" * 30, requested_by="owner_telegram")
    rows = log(runner)
    assert [r["decision"] for r in rows] == ["waiting_for_owner", "approved", "waiting_for_owner", "rejected",
                                             "refused", "refused"]
    assert rows[0]["argv"] == ["mkdir", "logged"] and rows[0]["work"] == str(work.resolve())
    assert all("ts" in r for r in rows) and "exit_code" in rows[1]
    assert "gsk_" not in runner.log_path.read_text(encoding="utf-8")


def test_version_and_calibration_untouched():
    from calibrated_assistant import __version__, policy
    from calibrated_assistant.config import Config
    assert __version__ == policy.VERSION_LOCK == "1.1"
    assert (Config().idk_threshold, Config().risky_cap) == (0.55, 0.95)
