"""Owner's spec, stage 1: persistent memory with history, a task list that survives restarts, capability skills."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

from calibrated_assistant import academy as ac
from calibrated_assistant import evidence as ev
from calibrated_assistant import sandbox
from calibrated_assistant import skills as sk
from calibrated_assistant import tasks as tm
from calibrated_assistant.notes import Notes


# ------------------------------------------------------------------ 1. memory

def test_a_changed_fact_keeps_its_old_value_and_the_date(tmp_path):
    n = Notes(tmp_path / "n.sqlite3")
    a = n.add("الوسيط: Interactive Brokers", topic="الوسيط", origin="telegram")
    assert a.created_at and a.origin == "telegram"
    n.update(a.id, fact="الوسيط: Tastytrade", by="telegram")
    n.update(a.id, fact="الوسيط: Schwab", by="telegram")
    h = n.history(a.id)
    assert [x["old_fact"] for x in h] == ["الوسيط: Interactive Brokers", "الوسيط: Tastytrade"]
    assert all(x["changed_at"] and x["changed_by"] == "telegram" for x in h)
    n.update(a.id, fact="الوسيط: Schwab")                       # same value: no history line
    assert len(n.history(a.id)) == 2
    n.forget(a.id)
    assert n.history(a.id) == [] and n.get(a.id) is None       # forgotten means gone, history too


def test_memory_survives_a_restart(tmp_path):
    p = tmp_path / "n.sqlite3"
    a = Notes(p).add("I trade QQQ in the NY session", origin="telegram")
    again = Notes(p)
    assert again.get(a.id).fact == "I trade QQQ in the NY session"


def _bot(tmp_path, monkeypatch):
    monkeypatch.setenv("OTHMAN_DATA_DIR", str(tmp_path / "data"))
    from test_telegram import OWNER, make_bot, upd
    bot, api, _ = make_bot(tmp_path)
    bot.notes = Notes(tmp_path / "notes.sqlite3")
    return bot, api, OWNER, upd


def test_remember_memory_search_and_forget_from_telegram(tmp_path, monkeypatch):
    bot, api, OWNER, upd = _bot(tmp_path, monkeypatch)
    bot.handle_update(upd(1, OWNER, "/remember الوسيط: Interactive Brokers"))
    assert "✅" in api.texts()[-1]
    bot.handle_update(upd(2, OWNER, "/remember الوسيط: Tastytrade"))
    assert "حدّثت" in api.texts()[-1] and "Interactive Brokers" in api.texts()[-1]
    bot.handle_update(upd(3, OWNER, "/remember بتداول QQQ و IWM بجلسة نيويورك"))
    bot.handle_update(upd(4, OWNER, "/memory"))
    out = api.texts()[-1]
    assert "Tastytrade" in out and "QQQ" in out and "تغيّرت 1 مرة" in out and "أنت" in out
    bot.handle_update(upd(5, OWNER, "/memory QQQ"))
    assert "QQQ" in api.texts()[-1] and "Tastytrade" not in api.texts()[-1]
    nid = bot.notes.search("QQQ")[0].id
    bot.handle_update(upd(6, OWNER, f"/forget {nid}"))
    assert "نسيت" in api.texts()[-1] and bot.notes.get(nid) is None
    bot.handle_update(upd(7, OWNER, "/forget nope-1"))
    assert "ما لقيت" in api.texts()[-1]


# ------------------------------------------------------------------ 2. tasks that survive restarts

def test_after_a_restart_open_tasks_resume_except_those_waiting_on_the_owner(tmp_path):
    p = tmp_path / "t.sqlite3"
    s = tm.TaskStore(p)
    a = s.add("research", "how do ReAct agents work", lang="en")
    b = s.add("research", "compare two brokers", lang="en")
    s.claim_next("pc")                                           # a starts...
    s.wait_on_owner(b.id, "which brokers should I compare?")
    s2 = tm.TaskStore(p)                                         # ...and the PC restarts
    s2.recover("pc")
    ra, rb = s2.get(a.id), s2.get(b.id)
    assert ra.status == "queued" and "resumed after a restart" in ra.resume_note
    assert rb.status == "waiting_on_owner" and "which brokers" in rb.resume_note
    claimed = s2.claim_next("pc")
    assert claimed.id == a.id and s2.claim_next("pc") is None    # the waiting one is never picked up
    s2.release(b.id, "IBKR vs Schwab")
    assert s2.get(b.id).status == "queued" and s2.get(b.id).resume_note == "IBKR vs Schwab"
    assert {t.id for t in s2.open_tasks()} == {a.id, b.id}


def test_status_names_follow_the_owners_spec():
    assert tm.T["en"]["status"]["running"] == "in_progress"
    assert set(tm.T["en"]["status"].values()) >= {"queued", "in_progress", "waiting_on_owner", "done", "canceled"}
    t = tm.Task(id="x", kind="research", request="r", status="waiting_on_owner", resume_note="needs your answer")
    assert "بستنى ردّك" in tm.format_task_line(t, "ar") and "needs your answer" in tm.format_task_status(t, "en")


# ------------------------------------------------------------------ 3. capability skills: UNTESTED until the academy

CAPS = ("persistent-memory-with-history", "resumable-task-queue", "security-policy-gate")


def test_new_capabilities_ship_as_untested_skills_that_only_the_academy_can_test(tmp_path):
    store = sk.SkillStore(tmp_path)
    for name in CAPS:
        s = store.get(name)
        assert s.status == sk.UNTESTED and s.academy_task.startswith("l2-")
        with pytest.raises(sk.SkillError, match="academy task"):
            sk.test_skill(store, name, runner=lambda code: None)   # its own code passing proves nothing


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX sandbox limits path")
def test_passing_the_academy_task_makes_the_capability_tested(tmp_path):
    run = lambda c: sandbox.run_python(c, force=True, timeout=20)
    bank = tmp_path / "bank"
    bank.mkdir()
    hidden = [{"id": f"h{i}", "name": f"n{i}", "expr": f"remember_ok({i})", "expect": i} for i in range(3)]
    tasks = [{"id": tid, "type": "task", "brief": "remember_ok(x) returns x", "entry": ["remember_ok"],
              "examples": [], "hidden": hidden}
             for tid in ("l2-fact-history", "l2-task-resume", "l2-action-gate", "l2-extra")]
    (bank / "level-1.json").write_text(json.dumps({"tasks": tasks}))
    store = sk.SkillStore(tmp_path / "skills")
    a = ac.Academy(ev.Ledger(tmp_path / "l.jsonl"), store, ac.ExamBank(bank), runner=run)
    solver = lambda t, h: {"code": "def remember_ok(x):\n    return x\n", "p_pass": 0.9}
    a.take_exam(1, solver, model_name="oracle", seed=1)          # a fake model credits nothing
    assert all(store.get(n).status == sk.UNTESTED for n in CAPS)
    a.take_exam(1, solver, model_name="api.groq.com:openai/gpt-oss-120b", seed=2)
    assert all(store.get(n).status == sk.TESTED for n in CAPS)
    rec = [r for r in a.ledger.records("skill_test") if r["result"].get("via") == "academy"]
    assert len(rec) == 3 and all(r["refs"] for r in rec)
    s = store.get("security-policy-gate")
    s.code += "\n# edited"
    assert s.status == sk.UNTESTED                                # editing voids it, as for every skill
