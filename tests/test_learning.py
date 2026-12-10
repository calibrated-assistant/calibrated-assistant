"""Self-learning rule (Dec 2026): gaps from four sources, lessons only from allowed sources, UNTESTED skills never
used, practice against hidden tests he cannot read, daily limits, and /learning off."""
import ast
import json
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from calibrated_assistant import academy as ac, evidence as ev, learning as L, roles, sandbox, skills as sk
from calibrated_assistant.notes import Notes

SAMPLE = Path(__file__).parent / "fixtures" / "academy_bank_sample"
SRC = Path(__file__).parent.parent / "src" / "calibrated_assistant" / "learning.py"
GOOD_ADD = "def add(a, b):\n    return a + b\n"
BAD_ADD = "def add(a, b):\n    return a - b\n"


run = sandbox.runner(force=True, timeout=20)      # the real isolated sandbox (marked runner)


class FakeModel:
    """The routine model. Records every prompt it is shown."""
    name = "api.groq.com:openai/gpt-oss-120b"

    def __init__(self, code=GOOD_ADD, used=(1,), other_sites=()):
        self.code, self.used, self.other_sites, self.seen = code, list(used), list(other_sites), []

    def complete_json(self, system, user, **kw):
        self.seen.append(system + "\n" + user)
        if system == L._LEARN_SYSTEM:
            return json.dumps({"summary_ar": "الدالة add بترجع مجموع الرقمين", "lesson": "add returns a + b sample",
                               "code": "", "used": self.used, "other_sites": self.other_sites})
        return json.dumps({"diagnosis": "first try", "fix": "", "code": self.code, "p_pass": 0.8})


@pytest.fixture
def world(tmp_path):
    bank = tmp_path / "bank"
    shutil.copytree(SAMPLE, bank)
    store = sk.SkillStore(tmp_path / "skills", seeds=False)
    acad = ac.Academy(ev.Ledger(tmp_path / "ledger.jsonl"), store, ac.ExamBank(bank), runner=run)
    notes = Notes(tmp_path / "notes.sqlite3")
    notes.add("the sample add function returns the sum: add(a, b) is a + b", topic="sample add")
    switch = L.Switch(tmp_path / "switch.json")
    switch.set(True)

    def make(model=None, **kw):
        return L.Learner(L.GapStore(tmp_path / "learning.sqlite3"), switch, academy=acad, skills=store,
                         model=model or FakeModel(), notes=notes, **kw)
    return make


# ------------------------------------------------------------ 1. gaps from the four sources

def test_gaps_from_all_four_sources(world, tmp_path):
    class Mem:
        def episodes(self, limit=500, category=None):
            return [{"statement": "BTC above 100k on 1 Dec", "qid": "q1", "answer": "yes", "truth": False},
                    {"statement": "ETH above 3k on 1 Dec", "qid": "q2", "answer": "no", "truth": False},   # right
                    {"statement": "unresolved", "qid": "q3", "answer": "yes", "truth": None}]
    lr = world(memory=Mem())
    assert lr.note_idk("هل الدالة add بتجمع؟") is not None
    assert lr.note_idk("هل الدالة add بتجمع؟") is None                     # one gap per question
    assert lr.note_correction("add subtracts", "غلط، add بتجمع a + b") is not None
    lr.academy.ledger.append("exam_attempt", "level-1", inputs={}, model="m", result={},
                             evidence={"tasks": [{"task": "s-add", "topic": "sample", "passed": False},
                                                 {"task": "s-rev", "topic": "sample", "passed": True}]},
                             limits={"x": "y"})
    assert lr.collect_academy() == 1
    assert lr.collect_mizan() == 1                                           # only the wrong, resolved answer
    assert {g.source for g in lr.gaps.list()} == {"idk", "correction", "academy", "mizan"}


def test_secrets_never_become_gaps(world):
    lr = world()
    assert lr.note_correction("", "my key is gsk_" + "A" * 40) is None


def test_correction_markers():
    assert L.looks_like_correction("غلط، الجواب 5")
    assert L.looks_like_correction("wrong: it's 5")
    assert L.looks_like_correction("لا، مش صح، الجواب 7")
    assert not L.looks_like_correction("شكراً كتير")
    # strict (T-27): ordinary chat that merely contains a marker is not a correction
    assert not L.looks_like_correction("actually it's 5")
    assert not L.looks_like_correction("بدي أعرف الصح عن هالموضوع")
    assert not L.looks_like_correction("هل هاد غلط؟")
    assert not L.looks_like_correction("غلط " + "x" * 500)
    assert not L.looks_like_correction("/correct غلط")


def test_learning_module_never_touches_mizan_or_its_own_config():
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    names = {a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
    mods = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not ({"pool", "mcp_client", "mizan_news", "settings", "config"} & (names | mods))
    text = SRC.read_text(encoding="utf-8")
    for forbidden in ("add_host", "extra_hosts(", "write_settings", "settings.json", "subprocess", "open(__file__"):
        assert forbidden not in text


# ------------------------------------------------------------ 2-4. learn, UNTESTED, practise

def test_learn_then_practise_pass_makes_it_tested(world):
    m = FakeModel()
    lr = world(model=m)
    g = lr.note_idk("how does the sample add function work")
    r = lr.step()
    assert r["did"] == "learned" and r["task"] == "s-add"
    skill = lr.skills.get(r["skill"])
    assert skill.status in (sk.LEARNED, sk.UNTESTED) and f"gap:{g.id}" in skill.tags
    assert "practice:s-add" in skill.tags                                    # only a practice task can test it
    assert not skill.academy_task                                            # exam credit can never promote it (T-27)
    assert lr.gaps.get(g.id).detail["sources"]                                # the source it learned from
    r = lr.step()
    assert r["did"] == "tested"
    assert lr.skills.get(skill.id).status == sk.TESTED and lr.gaps.get(g.id).status == "tested"
    recs = lr.academy.ledger.records("task_attempt", "practice")
    assert recs and recs[-1]["inputs"]["ref"] == f"gap:{g.id}" and recs[-1]["result"]["all_passed"]
    assert lr.academy.ledger.verify() == (True, None)


def test_practise_fail_three_times_then_waits_a_day(world):
    lr = world(model=FakeModel(code=BAD_ADD))
    g = lr.note_idk("how does the sample add function work")
    lr.step()
    r = lr.step()
    assert r == {"did": "failed", "gap": g.id, "attempts": 3}
    after = lr.gaps.get(g.id)
    assert after.status == "waiting" and after.next_try > L._iso(L._now() + timedelta(hours=23))
    skill = lr.skills.get(after.skill)
    assert skill.status == sk.FAILED and any(s.startswith("diagnosis:") for s in skill.steps)
    assert lr.step()["did"] == "nothing"                                     # not retried before tomorrow
    later = world(model=FakeModel(), clock=lambda: L._now() + timedelta(days=1, hours=1))
    assert later.step()["did"] == "tested"


def test_no_source_means_no_skill(world):
    lr = world(model=FakeModel(used=()))
    g = lr.note_idk("how does the sample add function work")
    assert lr.step()["did"] == "no_source"
    assert lr.gaps.get(g.id).status == "no_source" and not lr.skills.list()
    lr2 = world()
    g2 = lr2.note_idk("quantum chromodynamics lattice gauge")              # nothing in the notes covers it
    assert lr2.step()["did"] == "no_source" and lr2.gaps.get(g2.id).status == "no_source"


def test_gap_without_a_bank_task_stays_untested(world):
    lr = world()
    lr.notes.add("sourdough starter needs flour and water fed daily", topic="sourdough starter")
    g = lr.note_idk("how to feed a sourdough starter flour water")
    r = lr.step()
    assert r["did"] == "learned" and r["task"] == ""
    assert lr.gaps.get(g.id).status == "needs_task"
    assert lr.skills.get(r["skill"]).status != sk.TESTED


def test_untested_skill_is_never_used_in_answers(world, tmp_path):
    lr = world()
    lr.note_idk("how does the sample add function work")
    sid = lr.step()["skill"]

    class Rec:
        systems = []

        def complete_json(self, system, user, **kw):
            self.systems.append(system)
            return "{}"
    m = Rec()
    roles.for_mode(m, "expert", topic="sample add function", skills=lr.skills, data_dir=tmp_path).complete_json("P", "u")
    assert sid not in m.systems[-1]
    assert sk.context_for(lr.skills, "sample add function") == ""
    lr.step()                                                                # practice passes -> TESTED
    assert lr.skills.get(sid).status == sk.TESTED
    assert sk.context_for(lr.skills, "sample add function") == ""            # ...but not before the owner's OK
    sk.approve(lr.skills, sid)
    assert sid in sk.context_for(lr.skills, "sample add function")


def test_othman_never_sees_the_expected_values(world):
    m = FakeModel(code=BAD_ADD)
    lr = world(model=m)
    lr.note_idk("how does the sample add function work")
    lr.step()
    lr.step()
    bank = json.loads((SAMPLE / "level-1.json").read_text(encoding="utf-8"))
    hidden = next(t for t in bank["tasks"] if t["id"] == "s-add")["hidden"]
    shown = "\n".join(m.seen)
    assert '"hidden"' not in shown
    for h in hidden:
        assert h["expr"] not in shown and h["id"] not in shown
    # and nothing he keeps (gap rows, skills) holds a hidden test either
    kept = json.dumps([g.__dict__ for g in lr.gaps.list()]) + json.dumps([s.to_dict() for s in lr.skills.list()])
    for h in hidden:
        assert h["expr"] not in kept
    # the module itself has no path to the bank: it only calls the academy's practice() and task_catalog()
    text = SRC.read_text(encoding="utf-8")
    assert "bank_dir" not in text and ".load(" not in text and "[\"hidden\"]" not in text


def test_suggested_sites_are_only_suggestions(world, monkeypatch):
    from calibrated_assistant import sites
    before = sites.allowed_hosts()
    lr = world(model=FakeModel(other_sites=["new-site.example.org", "https://docs.python.org/3/"]))
    lr.note_idk("how does the sample add function work")
    lr.step()
    assert sites.allowed_hosts() == before
    hosts = {s["host"] for s in lr.gaps.suggestions()}
    assert "new-site.example.org" in hosts and "مواقع بقترحها" in lr.report()


# ------------------------------------------------------------ 7. limits

def test_daily_gap_limit(world):
    lr = world(daily_gaps=2)
    for q in ("how does the sample add function work", "sample add returns sum", "sample add numbers again"):
        lr.note_idk(q)
    assert lr.step()["did"] != "daily_gap_limit"
    assert lr.step()["did"] != "daily_gap_limit"
    assert lr.step() == {"did": "daily_gap_limit"}


def test_daily_model_call_limit(world):
    m = FakeModel(code=BAD_ADD)
    lr = world(model=m, daily_calls=2)
    g = lr.note_idk("how does the sample add function work")
    lr.step()                                                                # 1 call to learn
    r = lr.step()                                                            # 1 practice call, then the limit
    assert r["did"] == "stopped" and "limit" in r["why"]
    assert len(m.seen) == 2 and lr.gaps.count("calls") == 2
    assert lr.gaps.get(g.id).status == "learned"                             # an interrupted practice is no verdict
    assert lr.step() == {"did": "daily_call_limit"}


def test_off_stops_at_once(world):
    m = FakeModel()
    lr = world(model=m)
    lr.note_idk("how does the sample add function work")
    lr.switch.set(False)
    assert lr.step() == {"did": "off"} and m.seen == []
    lr.switch.set(True)
    lr.step()
    lr.switch.set(False)                                                     # off between learning and practice
    assert lr.step() == {"did": "off"} and len(m.seen) == 1


def test_off_during_practice_stops_before_the_next_attempt(world):
    lr = world(model=FakeModel(code=BAD_ADD))
    g = lr.note_idk("how does the sample add function work")
    lr.step()
    inner = lr._counted_solver

    def solver_that_flips_off():
        s = inner()

        def solve(task, history):
            out = s(task, history)
            lr.switch.set(False)                                             # the owner sends /learning off
            return out
        return solve
    lr._counted_solver = solver_that_flips_off
    r = lr.step()
    assert r["did"] == "stopped"
    assert lr.gaps.get(g.id).status == "learned"


def test_switch_is_off_by_default(tmp_path):
    assert L.Switch(tmp_path / "none.json").on() is False


# ------------------------------------------------------------ 6. weekly report

def test_weekly_report_words_not_numbers(world):
    lr = world()
    lr.note_idk("how does the sample add function work")
    lr.step()
    lr.step()
    text = lr.report()
    assert "تقرير التعلّم الأسبوعي" in text and "صارت مختبرة: #1" in text
    assert "brier" not in text.lower() and "0." not in text


def test_weekly_report_due_sunday_evening_once(world):
    lr = world()
    from calibrated_assistant.tasks import local_tz
    sunday = datetime(2026, 12, 13, 20, 30, tzinfo=local_tz())
    assert L.due_weekly_report(lr, sunday)
    assert not L.due_weekly_report(lr, sunday - timedelta(hours=2))
    assert not L.due_weekly_report(lr, sunday - timedelta(days=1))


# ------------------------------------------------------------ Telegram: /learning, /correct, replies, /gaps

def test_telegram_learning_commands(world, tmp_path, monkeypatch):
    monkeypatch.setenv("OTHMAN_DATA_DIR", str(tmp_path / "data"))
    from test_telegram import OWNER, make_bot, upd
    bot, api, _ = make_bot(tmp_path)
    bot.handle_update(upd(1, OWNER, "/learning"))
    assert "مش مفعّل" in api.texts()[-1]
    bot.learner = world()
    bot.handle_update(upd(2, OWNER, "/learning off"))
    assert "وقّفت" in api.texts()[-1] and not bot.learner.switch.on()
    bot.handle_update(upd(3, OWNER, "/learning on"))
    assert bot.learner.switch.on() and "3 فجوات" in api.texts()[-1]
    bot.handle_update(upd(4, OWNER, "/correct الجواب الصح إنه add بتجمع"))
    assert "سجّلت تصحيحك" in api.texts()[-1]
    reply = upd(5, OWNER, "غلط، add بترجع a + b")
    reply["message"]["reply_to_message"] = {"message_id": 9, "from": {"id": 1, "is_bot": True}, "text": "add بتطرح"}
    bot.handle_update(reply)
    assert "سجّلت تصحيحك" in api.texts()[-1]
    gaps = bot.learner.gaps.list()
    assert [g.source for g in gaps] == ["correction", "correction"] and gaps[1].detail["original"] == "add بتطرح"
    bot.handle_update(upd(6, OWNER, "/gaps"))
    assert "#2 تصحيحك" in api.texts()[-1] and "مفتوحة" in api.texts()[-1]
    bot.handle_update(upd(7, OWNER, "/learning status"))
    assert "شغّال" in api.texts()[-1] and "فجوات مفتوحة: 2" in api.texts()[-1]


def test_an_idk_answer_becomes_a_gap_and_a_confident_one_does_not(world, tmp_path, monkeypatch):
    monkeypatch.setenv("OTHMAN_DATA_DIR", str(tmp_path / "data"))
    from test_telegram import OWNER, FakeLlm, make_bot, upd
    for first, expect in ((("yes", 0.52), ["idk"]), (("yes", 0.95), [])):
        bot, api, _ = make_bot(tmp_path / str(first[1]), model=FakeLlm(
            route={"kind": "claim", "lang": "ar", "statement": "X will happen tomorrow."}, first=first))
        bot.learner = world()
        before = len(bot.learner.gaps.list())
        bot.handle_update(upd(1, OWNER, "رح يصير X بكرا؟"))
        assert [g.source for g in bot.learner.gaps.list()[before:]] == expect
