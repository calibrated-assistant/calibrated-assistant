"""Autonomy hardening (T-27 review + owner's 10 Dec 2026 brief): sandbox-only practice, unsafe code blocked, academy
credit isolated from self-learned skills, owner approval, one runner (lock + lease), reflection journal, strategic
plans, calibration framing, and the PR #9 follow-ups in commands.py."""
import json
import os
import threading
import time
from datetime import datetime, timezone

import pytest

from calibrated_assistant import (academy as ac, autonomy, commands as C, journal as J, learning as L, sandbox,
                                  skills as sk, strategy as S, tasks as tm)
from calibrated_assistant.taskrun import calibration_note
from test_learning import BAD_ADD, GOOD_ADD, FakeModel, world  # noqa: F401  (fixture)


# ------------------------------------------------------------ 1. practice only through the isolated sandbox

def test_sandbox_runner_is_marked_and_plain_functions_are_not():
    assert sandbox.is_sandbox_runner(sandbox.runner(force=True))
    assert not sandbox.is_sandbox_runner(lambda code: None)
    assert not sandbox.is_sandbox_runner(None)


def test_default_academy_uses_the_marked_sandbox_runner(tmp_path):
    env = {"OTHMAN_SANDBOX": "1", "OTHMAN_DATA_DIR": str(tmp_path)}
    assert sandbox.is_sandbox_runner(ac.default_academy(env).runner)
    assert ac.default_academy({"OTHMAN_DATA_DIR": str(tmp_path)}).runner is None


def test_practice_refuses_a_runner_that_is_not_the_sandbox(world):
    lr = world()
    calls = []

    def bare(code):                       # what a careless caller might pass: plain exec-style runner
        calls.append(code)
        raise AssertionError("must never be called")
    lr.academy.runner = bare
    lr.note_idk("how does the sample add function work")
    assert lr.step()["did"] == "learned"
    r = lr.step()
    assert r["did"] == "stopped" and "sandbox" in r["why"] and calls == []


def test_unsafe_code_never_reaches_the_sandbox(world):
    seen = []
    real = sandbox.runner(force=True, timeout=20)

    def spy(code):
        seen.append(code)
        return real(code)
    setattr(spy, sandbox.SANDBOX_MARK, True)
    lr = world(model=FakeModel(code="import subprocess\ndef add(a, b):\n    return a + b\n"))
    lr.academy.runner = spy
    lr.note_idk("how does the sample add function work")
    lr.step()
    r = lr.step()
    assert r["did"] == "failed"
    assert not any("subprocess" in c for c in seen)
    recs = lr.academy.ledger.records("task_attempt", "practice")
    assert recs and all("blocked before the sandbox" in x["evidence"]["diagnosis"] for x in recs)


@pytest.mark.parametrize("code", ["import os; os.system('id')", "__import__('socket')", "eval('1+1')",
                                  "open('x', 'w').write('1')", "import ctypes"])
def test_static_check_catches_escape_attempts(code):
    assert sandbox.static_check(code)


def test_static_check_allows_plain_code():
    assert sandbox.static_check(GOOD_ADD) == "" and sandbox.static_check("evaluation = 3\nretrieval = 2") == ""


# ------------------------------------------------------------ 2. academy credit never promotes a self-learned skill

def _learned(store, tag):
    s = sk.Skill(name="learned-gap-9", problem="sample add", steps=["x"], code=GOOD_ADD, origin="task",
                 tags=["learned", "gap:9", tag])
    store.save(s)
    return s


@pytest.mark.parametrize("tag", ["practice:s-add", "academy:s-add"])
def test_exam_credit_skips_self_learned_skills(world, tag):
    lr = world()
    _learned(lr.skills, tag)
    lr.academy._credit_capability_skills([{"task": "s-add", "passed": True}], [], "api.groq.com:real-model")
    assert lr.skills.get("learned-gap-9").status != sk.TESTED


def test_exam_credit_still_works_for_owner_capability_skills(world):
    lr = world()
    lr.skills.save(sk.Skill(name="cap-add", problem="add", steps=["x"], code=GOOD_ADD, origin="owner",
                            tags=["academy:s-add"]))
    lr.academy._credit_capability_skills([{"task": "s-add", "passed": True}], [], "api.groq.com:real-model")
    assert lr.skills.get("cap-add").status == sk.TESTED


def test_a_self_learned_skill_cannot_be_tested_by_running_its_own_code(world):
    lr = world()
    _learned(lr.skills, "practice:s-add")
    with pytest.raises(sk.SkillError):
        sk.test_skill(lr.skills, "learned-gap-9", runner=sandbox.runner(force=True))


def test_practice_records_never_count_as_exam_credit(world):
    lr = world()
    lr.note_idk("how does the sample add function work")
    lr.step()
    lr.step()
    assert lr.academy.ledger.records("task_attempt", "practice")
    assert lr.academy.exams(1) == [] and not lr.academy.gate(1).passed
    assert lr.academy.calibration(1, FakeModel.name)["attempts"] == 0


# ------------------------------------------------------------ 3. explicit owner visibility and approval

def test_tested_skill_needs_owner_ok_and_an_edit_voids_it(world):
    sent = []
    lr = world(send=sent.append)
    lr.note_idk("how does the sample add function work")
    sid = lr.step()["skill"]
    with pytest.raises(sk.SkillError):
        sk.approve(lr.skills, sid)                     # not TESTED yet
    assert lr.step()["did"] == "tested"
    assert sent and sid in sent[-1] and "approve" in sent[-1]
    s = lr.skills.get(sid)
    assert s.status == sk.TESTED and not sk.usable(s)
    sk.approve(lr.skills, sid)
    assert sk.usable(lr.skills.get(sid))
    s = lr.skills.get(sid)
    s.code += "\n# edited\n"
    lr.skills.save(s)                                  # an edit clears the test and voids the approval
    assert not sk.usable(lr.skills.get(sid))
    sk.revoke(lr.skills, sid)
    assert not any(t.startswith(sk.OWNER_OK) for t in lr.skills.get(sid).tags)


# ------------------------------------------------------------ 4. one runner: host-wide lock + leader lease

def test_runner_lock_is_exclusive_and_released(tmp_path):
    a, b = autonomy.RunnerLock(tmp_path / "autonomy.lock"), autonomy.RunnerLock(tmp_path / "autonomy.lock")
    assert a.try_acquire() and a.try_acquire()         # re-entrant for its holder
    assert not b.try_acquire()
    a.release()
    assert b.try_acquire()
    b.release()


class _Lease:
    def __init__(self, leader):
        self.leader = leader

    def is_leader(self):
        return self.leader


def test_gate_needs_the_lease_and_the_lock(tmp_path):
    lock = autonomy.RunnerLock(tmp_path / "l")
    assert not autonomy.make_gate(lock, _Lease(False))() and not lock.held   # standby never takes the lock
    assert autonomy.make_gate(lock, _Lease(True))()
    assert autonomy.make_gate(lock, None)()            # web-only mode (no lease): the lock alone
    other = autonomy.RunnerLock(tmp_path / "l")
    assert not autonomy.make_gate(other, None)()
    lock.release()


class _SpyLearner:
    def __init__(self):
        self.n = 0
        self.switch = type("S", (), {"on": staticmethod(lambda: True)})()
        self.gaps = type("G", (), {"count": staticmethod(lambda *a, **k: 1), "bump": staticmethod(lambda *a: 1)})()
        self.clock = lambda: datetime(2026, 12, 10, 10, tzinfo=timezone.utc)
        self.mu = threading.Lock()

    def step(self):
        with self.mu:
            self.n += 1
        return {"did": "nothing"}


def test_two_loops_on_one_data_folder_never_both_run(tmp_path):
    spies, stops = [_SpyLearner(), _SpyLearner()], []
    for s in spies:                                    # two processes = two lock objects on the same file
        gate = autonomy.make_gate(autonomy.RunnerLock(tmp_path / "autonomy.lock"), None)
        stop = threading.Event()
        stops.append(stop)
        threading.Thread(target=L.run_loop, args=(s,), kwargs={"send": lambda t: None, "stop": stop,
                                                                "interval": 0.01, "gate": gate}, daemon=True).start()
    time.sleep(0.4)
    for st in stops:
        st.set()
    counts = sorted(s.n for s in spies)
    assert counts[0] == 0 and counts[1] > 0


def test_standby_host_never_steps():
    spy, stop = _SpyLearner(), threading.Event()
    th = threading.Thread(target=L.run_loop, args=(spy,), kwargs={"send": lambda t: None, "stop": stop,
                                                                  "interval": 0.01, "gate": lambda: False})
    th.start()
    time.sleep(0.15)
    stop.set()
    th.join(2)
    assert spy.n == 0


def test_interval_is_throttled():
    assert autonomy.interval({}) == 900.0
    assert autonomy.interval({"OTHMAN_AUTONOMY_INTERVAL": "5"}) == autonomy.MIN_INTERVAL


# ------------------------------------------------------------ 5. reflection journal

class ReflectModel:
    name = "api.groq.com:openai/gpt-oss-120b"

    def __init__(self):
        self.calls = 0

    def complete_json(self, system, user, **kw):
        self.calls += 1
        assert "digest" not in system.lower() or "tasks" in user
        return json.dumps({"summary_ar": "يوم فيه مهمة فشلت ومهمة نجحت", "went_well": ["خلصت البحث"],
                           "went_wrong": ["فشلت مهمة تلخيص"],
                           "lessons": [{"lesson_ar": "لازم أقسّم الملفات الطويلة", "evidence": "task failed",
                                        "confidence": 0.99}],
                           "insights": ["التلخيص بده مصادر أقصر"],
                           "draft_skills": [{"name": "split long docs", "problem": "long files time out",
                                             "steps": ["قسّم", "لخّص كل قسم"]}] * 3,
                           "questions_for_owner": ["بدك تلخيص أقصر؟"], "next_focus": ["التلخيص"],
                           "confidence": 0.95})


def _reflector(tmp_path, model, on=True, clock=None):
    switch = L.Switch(tmp_path / "sw.json")
    switch.set(on)
    gaps = L.GapStore(tmp_path / "learning.sqlite3")
    gaps.add("idk", "what is MemGPT paging")
    tasks = tm.TaskStore(tmp_path / "tasks.sqlite3")
    t = tasks.add("summarize", "لخّص ورقة ReAct")
    store = sk.SkillStore(tmp_path / "skills", seeds=False)
    return J.Reflector(J.JournalStore(tmp_path / "journal.sqlite3"), switch=switch, gaps=gaps, model=model,
                       tasks=tasks, skills=store, clock=clock or (lambda: datetime.now(timezone.utc))), t


def test_reflection_writes_a_calibrated_structured_entry(tmp_path):
    m = ReflectModel()
    rf, _ = _reflector(tmp_path, m)
    r = rf.reflect("manual")
    e = r["entry"]
    d = e["data"]
    assert r["did"] == "reflected" and m.calls == 1 and rf.gaps.count("calls") == 1
    assert d["lessons"][0]["confidence"] == J.REFLECT_CAP and e["confidence"] <= J.REFLECT_CAP
    assert d["lessons"][0]["label"] == "فرضية"
    assert len(d["drafts_saved"]) == J.MAX_DRAFTS
    for sid in d["drafts_saved"]:
        s = rf.skills.get(sid)
        assert s.status == sk.LEARNED and "reflection" in s.tags and not sk.usable(s)
    text = J.format_entry(e)
    assert "فرضيات" in text and "70%" in text and "لازم أقسّم" in text


def test_reflection_without_model_or_budget_invents_nothing(tmp_path):
    rf, _ = _reflector(tmp_path, None)
    d = rf.reflect("manual")["entry"]["data"]
    assert d["lessons"] == [] and d["label"] == "count only"
    m = ReflectModel()
    rf2, _ = _reflector(tmp_path / "b", m)
    for _ in range(L.DAILY_CALLS):
        rf2.gaps.bump("calls")
    assert rf2.reflect("manual")["entry"]["data"]["label"] == "count only" and m.calls == 0


def test_daily_reflection_only_when_on_after_22_and_once(tmp_path):
    late = datetime(2026, 12, 10, 21, 0, tzinfo=timezone.utc)     # 23:00 Jerusalem
    early = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
    rf, _ = _reflector(tmp_path, ReflectModel(), on=True, clock=lambda: late)
    assert rf.maybe_daily()["did"] == "reflected"
    assert rf.maybe_daily() is None
    rf_off, _ = _reflector(tmp_path / "off", ReflectModel(), on=False, clock=lambda: late)
    assert rf_off.maybe_daily() is None and rf_off.reflect("daily")["did"] == "off"
    rf_early, _ = _reflector(tmp_path / "early", ReflectModel(), on=True, clock=lambda: early)
    assert rf_early.maybe_daily() is None


def test_reflection_daily_limit(tmp_path):
    rf, _ = _reflector(tmp_path, None)
    for _ in range(J.DAILY_MAX):
        assert rf.reflect("manual")["did"] == "reflected"
    assert rf.reflect("manual")["did"] == "daily_limit"


# ------------------------------------------------------------ 6. strategic plans

class PlanModel:
    name = "api.groq.com:openai/gpt-oss-120b"

    def __init__(self, conf=0.9, pm_conf=0.6):
        self.conf, self.pm_conf, self.systems = conf, pm_conf, []

    def complete_json(self, system, user, **kw):
        self.systems.append(system)
        if system == S._PREMORTEM:
            return json.dumps({"failure_story_ar": "ما لقينا وقت", "weakest_assumption_ar": "عندنا 10 ساعات بالأسبوع",
                               "extra_risks": [{"risk_ar": "تعب", "likelihood": "high", "impact": "medium",
                                                "mitigation_ar": "استراحة"}], "confidence": self.pm_conf})
        base = {"title_ar": "قناة يوتيوب للوكلاء", "goal_ar": "1000 مشترك جديد", "horizon": "90 days",
                "vision_ar": "قناة مرجعية", "assumptions": [{"text_ar": "عندنا 10 ساعات بالأسبوع", "confidence": 1.4}],
                "phases": [{"name_ar": "تأسيس", "goal_ar": "5 فيديوهات", "weeks": 3, "milestones": ["أول فيديو"]},
                           {"name_ar": "نمو", "goal_ar": "تعاون", "weeks": 99, "milestones": []}],
                "risks": [{"risk_ar": "خوارزمية", "likelihood": "weird", "impact": "high", "mitigation_ar": "شورتس"}],
                "next_actions": [{"action_ar": "اكتب أول سكربت", "owner": "othman", "when": "اليوم"}],
                "kpis": ["مشتركين"], "open_questions": ["أي لغة؟"], "basis": [1, 42], "confidence": self.conf}
        if system == S._REFINE:
            base["changes_ar"] = ["قصّرت المدة"]
            base["horizon"] = "60 days"
        return json.dumps(base)


def test_plan_is_structured_and_calibrated(tmp_path):
    st = S.Strategist(S.StrategyStore(tmp_path / "s.sqlite3"), model=PlanModel(conf=0.9, pm_conf=0.65))
    rec = st.build("أطلق قناة يوتيوب عن بناء الوكلاء خلال 3 شهور")
    p = rec["plan"]
    assert p["confidence"] == 0.65 and not p["uncertain"]           # capped at 0.70, then lowered by the pre-mortem
    assert p["assumptions"][0]["confidence"] == 0.95 and p["phases"][1]["weeks"] == 52
    assert p["risks"][0]["likelihood"] == "medium" and len(p["risks"]) == 2
    assert p["next_actions"][0]["owner"] == "Othman" and p["basis"] == []   # unknown source numbers dropped
    assert p["premortem"]["weakest_assumption_ar"]
    text = S.format_plan(rec)
    assert "ثقتي" in text and "65%" in text and "رهانات" in text and "المرحلة 1" in text


def test_premortem_can_only_lower_confidence_and_low_means_uncertain(tmp_path):
    st = S.Strategist(S.StrategyStore(tmp_path / "s.sqlite3"), model=PlanModel(conf=0.6, pm_conf=0.7))
    assert st.build("goal one here")["plan"]["confidence"] == 0.6
    st2 = S.Strategist(S.StrategyStore(tmp_path / "s2.sqlite3"), model=PlanModel(conf=0.52, pm_conf=0.5))
    rec = st2.build("goal two here")
    assert rec["plan"]["uncertain"] and "ما بعرف بشكل أكيد" in S.format_plan(rec)


def test_refine_keeps_versions(tmp_path):
    st = S.Strategist(S.StrategyStore(tmp_path / "s.sqlite3"), model=PlanModel())
    rec = st.build("goal for refining")
    rec2 = st.refine(rec["id"], "قصّر المدة لشهرين")
    assert rec2["version"] == 2 and rec2["plan"]["horizon"] == "60 days" and rec2["history"][0]["version"] == 1
    assert rec2["plan"]["changes_ar"] == ["قصّرت المدة"]


def test_plan_limits_secrets_and_stub(tmp_path):
    from calibrated_assistant.notes import NoteError
    st = S.Strategist(S.StrategyStore(tmp_path / "s.sqlite3"), model=PlanModel(), daily_plans=1)
    st.build("first goal ok")
    with pytest.raises(S.StrategyError):
        st.build("second goal today")
    with pytest.raises(NoteError):
        S.Strategist(S.StrategyStore(tmp_path / "t.sqlite3"), model=PlanModel()).build("my key gsk_" + "A" * 40)
    with pytest.raises(S.StrategyError):
        S.Strategist(S.StrategyStore(tmp_path / "u.sqlite3"), model=None).build("a real goal")


# ------------------------------------------------------------ 7. calibration framing on background tasks

def _task(kind, result, conf, lang="ar"):
    return tm.Task(id="t1", kind=kind, request="x", lang=lang, result=result, confidence=conf, status="done")


def test_task_calibration_footer():
    assert "ثقتي: 82%" in calibration_note(_task("research", "نتيجة", 0.82))
    assert "مسودة" in calibration_note(_task("summarize", "ملخص", None))
    assert "فرضيات" in calibration_note(_task("reflect", "أفكار", 0.6))
    assert calibration_note(_task("think", "ما بعرف بشكل أكيد. ...", None)) == ""   # already framed
    assert calibration_note(_task("reminder", "اشرب مي", None)) == ""
    assert "Confidence: 70%" in calibration_note(_task("analyze", "result", 0.7, lang="en"))


# ------------------------------------------------------------ 8. PR #9 follow-ups (commands.py)

@pytest.mark.parametrize("word", ["a b", 'x"y z', "it's", "a\"b'c d", "", "plain", "C:\\dir\\f.txt"])
def test_quote_round_trips(word):
    assert C.split_words(C._quote(word)) == [word]


def test_git_repo_redirection_is_refused(tmp_path):
    allp = C.APPROVAL_PROGRAMS
    for cmd in ("git --git-dir=sub/.git log", "git --work-tree=sub status", "git --git-dir sub/.git status",
                "git --namespace=x log"):
        assert C.plan(cmd, tmp_path, approval_programs=allp).kind == "refused", cmd


def test_file_ops_never_touch_a_git_folder(tmp_path):
    (tmp_path / "evil").mkdir()
    allp = C.APPROVAL_PROGRAMS
    for cmd in ("cp -r evil .git", "mkdir .git/hooks", "mv evil sub/.git", "rm -r .git", "cp evil .othman-no-hooks"):
        assert C.plan(cmd, tmp_path, approval_programs=allp).kind == "refused", cmd
    assert C.plan("mkdir notes", tmp_path, approval_programs=allp).kind == "approval"
    code, out = C.run_file_op(["mkdir", ".git/hooks"], tmp_path)
    assert code == 126 and not (tmp_path / ".git").exists()


def test_git_hooks_point_outside_the_work_folder(tmp_path):
    env = C._child_env("git", tmp_path / "work")
    keys = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))}
    assert keys["core.hooksPath"] == os.devnull and keys["core.fsmonitor"] == "false"


# ------------------------------------------------------------ 9. Telegram: strict corrections, plan, journal, approve

def test_ordinary_reply_to_othman_is_not_swallowed_as_a_correction(world, tmp_path, monkeypatch):
    monkeypatch.setenv("OTHMAN_DATA_DIR", str(tmp_path / "data"))
    from test_telegram import OWNER, make_bot, upd
    bot, api, _ = make_bot(tmp_path)
    bot.learner = world()
    reply = upd(5, OWNER, "actually can you also explain the ReAct loop")
    reply["message"]["reply_to_message"] = {"message_id": 9, "from": {"id": 1, "is_bot": True}, "text": "..."}
    bot.handle_update(reply)
    assert bot.learner.gaps.list() == [] and not any("سجّلت تصحيحك" in x for x in api.texts())


def test_telegram_plan_journal_and_approve(world, tmp_path, monkeypatch):
    monkeypatch.setenv("OTHMAN_DATA_DIR", str(tmp_path / "data"))
    from test_telegram import OWNER, make_bot, upd
    bot, api, _ = make_bot(tmp_path)
    bot.handle_update(upd(1, OWNER, "/plan هدف"))
    assert "مش مفعّل" in api.texts()[-1]
    bot.strategist = S.Strategist(S.StrategyStore(tmp_path / "s.sqlite3"), model=PlanModel())
    bot.handle_update(upd(2, OWNER, "/plan أطلق قناة يوتيوب عن الوكلاء"))
    assert "المرحلة 1" in api.texts()[-1] and "ثقتي" in api.texts()[-1]
    rf, _ = _reflector(tmp_path / "r", ReflectModel())
    bot.reflector = rf
    bot.handle_update(upd(3, OWNER, "/reflect_now"))
    assert "🪞 تأمل #1" in api.texts()[-1] and "70%" in api.texts()[-1]
    bot.handle_update(upd(4, OWNER, "/journal"))
    assert "🪞 تأمل #1" in api.texts()[-1]
    bot.learner = world()
    bot.learner.note_idk("how does the sample add function work")
    sid = bot.learner.step()["skill"]
    bot.learner.step()
    bot.handle_update(upd(5, OWNER, "/learning skills"))
    assert sid in api.texts()[-1] and "بتستنى موافقتك" in api.texts()[-1]
    bot.handle_update(upd(6, OWNER, f"/learning approve {sid}"))
    assert "وافقت" in api.texts()[-1] and sk.usable(bot.learner.skills.get(sid))
