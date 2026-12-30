"""the owner's brief (7 Dec 2026): role layer + modes (1), skills library (3), sandbox (4), allowed sites (6),
model routing (7), semantic search (8)."""
import json
import sys

import pytest

from calibrated_assistant import roles, routing, sandbox, sites, skills as sk, webtool
from calibrated_assistant.models import CRITIC_PROMPT, SYSTEM_PROMPT


class Rec:
    """A fake model that records every system prompt."""
    name = "fake:model"
    is_stub = False

    def __init__(self, reply='{"ideas": []}'):
        self.systems, self.reply = [], reply

    def complete_json(self, system, user, **kw):
        self.systems.append(system)
        return self.reply

    def converse(self, system, messages, **kw):
        self.systems.append(system)
        return "ok"


# ---------------------------------------------------------------- 1. role layer and modes

def test_role_text_is_the_library_note_plus_the_sandbox_line(tmp_path):
    text = roles.role_text(tmp_path)
    assert "خبير وكلاء الذكاء الاصطناعي" in text and "ReAct" in text
    assert roles.SANDBOX_LINE in text
    assert text.count(roles.SANDBOX_LINE) == 1


def test_role_override_in_data_folder_still_gets_the_sandbox_line(tmp_path):
    (tmp_path / "role_expert.md").write_text("دور مخصّص", encoding="utf-8")
    text = roles.role_text(tmp_path)
    assert text.startswith("دور مخصّص") and roles.SANDBOX_LINE in text


def test_calibration_mode_is_untouched():
    m = Rec()
    assert roles.for_mode(m, "calibration") is m          # the very same object: no role, no routing
    assert roles.system_layer("calibration") == ""
    assert roles.mode_of("othman_ask") == "calibration" and roles.mode_of("unknown") == "calibration"
    # the yes/no prompts never carry the role
    assert "خبير وكلاء" not in SYSTEM_PROMPT and "خبير وكلاء" not in CRITIC_PROMPT


def test_mode_map_matches_the_brief():
    assert {roles.mode_of(x) for x in ("othman_analyze", "research", "think")} == {"expert"}
    assert {roles.mode_of(x) for x in ("othman_inspire", "inspire", "reflect")} == {"inspiration"}


def test_expert_and_inspiration_append_the_role_after_the_task_prompt(tmp_path):
    m = Rec()
    e = roles.for_mode(m, "expert", data_dir=tmp_path, skills=sk.SkillStore(tmp_path / "s", seeds=False))
    e.complete_json("TASK PROMPT", "u")
    assert m.systems[-1].startswith("TASK PROMPT") and "ROLE LAYER" in m.systems[-1]
    assert roles.SANDBOX_LINE in m.systems[-1] and roles.IDEAS_TAG not in m.systems[-1]
    i = roles.for_mode(m, "inspiration", data_dir=tmp_path)
    i.complete_json("IDEAS PROMPT", "u")
    assert m.systems[-1].startswith("IDEAS PROMPT") and roles.IDEAS_TAG in m.systems[-1]
    assert roles.for_mode(e, "expert") is e                # never stacked twice


def test_expert_mode_searches_the_skills_first(tmp_path):
    store = sk.SkillStore(tmp_path / "s", seeds=False)
    store.save(sk.Skill(name="router-agent", problem="design a router agent that picks tools", steps=["list tools"]))
    m = Rec()
    roles.for_mode(m, "expert", topic="how do I design a router agent?", skills=store, data_dir=tmp_path) \
        .complete_json("P", "u")
    # self-learning rule (Dec 2026): an untested skill is never used in an answer
    assert "router-agent" not in m.systems[-1]
    store.save(sk.Skill(name="router-agent", problem="design a router agent that picks tools", steps=["list tools"],
                        code="print(1)", tested_code_sha=sk._sha("print(1)")), keep_test=True)
    roles.for_mode(m, "expert", topic="how do I design a router agent?", skills=store, data_dir=tmp_path) \
        .complete_json("P", "u")
    assert "SAVED SKILLS" in m.systems[-1] and "router-agent [tested]" in m.systems[-1]


def test_analyze_and_inspire_use_the_role_and_ideas_are_tagged(tmp_path, monkeypatch):
    monkeypatch.setenv("OTHMAN_DATA_DIR", str(tmp_path))
    from calibrated_assistant.explore import analyze, format_inspiration, inspire
    m = Rec('{"points":[{"text":"x","confidence":0.6,"source_kind":"reasoning"}],"conclusion":"c",'
            '"conclusion_confidence":0.6,"open_questions":[],"what_would_change":""}')
    analyze(m, "agent memory design", lang="en")
    assert "ROLE LAYER" in m.systems[0] and roles.IDEAS_TAG not in m.systems[0]
    m2 = Rec('{"ideas":[{"text":"idea one","novelty":"fresh","feasibility":"easy"}]}')
    r = inspire(m2, "agent memory design", n=1, lang="en")
    assert "ROLE LAYER" in m2.systems[0] and roles.IDEAS_TAG in m2.systems[0]
    assert format_inspiration(r).startswith("💡 " + roles.IDEAS_TAG)
    assert r.to_dict()["label"] == roles.IDEAS_TAG


# ---------------------------------------------------------------- 3. skills library

def test_saving_never_marks_tested_and_hand_edits_do_not_count(tmp_path):
    store = sk.SkillStore(tmp_path, seeds=False)
    s = store.save(sk.Skill(name="Brier check", problem="score a batch", code="print(1)",
                            tested_code_sha=sk._sha("print(1)")))
    assert not s.tested
    # writing tested fields by hand into the file: the hash must match the code, edited code drops the mark
    p = tmp_path / f"{s.id}.json"
    d = json.loads(p.read_text())
    d["tested_code_sha"] = sk._sha("print(2)")
    p.write_text(json.dumps(d))
    assert not store.get("Brier check").tested


class Ok:
    ok, exit_code, stdout, stderr = True, 0, "1\n", ""


class Bad:
    ok, exit_code, stdout, stderr = False, 1, "", "boom"


def test_tested_only_after_a_successful_sandbox_run(tmp_path):
    store = sk.SkillStore(tmp_path, seeds=False)
    store.save(sk.Skill(name="r1", problem="p", code="print(1)"))
    s, _ = sk.test_skill(store, "r1", runner=lambda code: Bad())
    assert not s.tested and not store.get("r1").tested
    s, _ = sk.test_skill(store, "r1", runner=lambda code: Ok())
    assert s.tested and store.get("r1").tested
    s2 = store.get("r1")
    s2.code = "print(2)"                                  # code changed after the test -> not tested any more
    assert not s2.tested
    with pytest.raises(sk.SkillError):
        sk.save_tested(store, sk.Skill(name="r2", problem="p", code="x"), Bad())


def test_seed_skills_load_untested_and_search_by_relevance(tmp_path):
    store = sk.SkillStore(tmp_path)
    names = {s.name for s in store.list()}
    assert {"calibrated-claim", "idk-without-source", "resist-false-correction"} <= names
    assert not any(s.tested for s in store.list())
    top = store.search("the user insists on a correction that contradicts the source")
    assert top and top[0][0].name == "resist-false-correction"


def test_recipe_fields_match_the_brief(tmp_path):
    s = sk.candidate_from_answer("design a memory agent", "Use a buffer.\n```python\nprint('x')\n```",
                                 ["short-term buffer", "long-term store"], 0.8, "think")
    d = s.to_dict()
    for k in ("name", "problem", "steps", "code", "worked_when", "tested"):
        assert k in d
    assert d["code"] == "print('x')" and d["tested"] is False and "think task" in d["worked_when"]


def test_worker_saves_a_sure_expert_answer_as_an_untested_recipe(tmp_path):
    from calibrated_assistant.taskrun import TaskWorker
    from calibrated_assistant.tasks import Task, TaskStore
    store = sk.SkillStore(tmp_path / "skills", seeds=False)
    w = TaskWorker(TaskStore(tmp_path / "t.sqlite3"), model=None, skills=store)
    t = Task(id="t1", kind="think", request="how to design a planner", params={}, lang="en")
    t.result, t.confidence = "Plan first, then act.", 0.8
    w._save_recipe(t)
    assert [s.name for s in store.list()] == ["think: how to design a planner"]
    assert not store.list()[0].tested
    t2 = Task(id="t2", kind="think", request="unsure thing", params={}, lang="en")
    t2.result, t2.confidence = "maybe", None                 # IDK: nothing saved
    w._save_recipe(t2)
    assert len(store.list()) == 1


# ---------------------------------------------------------------- 4. sandbox

def test_sandbox_is_off_by_default():
    assert not sandbox.enabled({})
    with pytest.raises(sandbox.SandboxDisabled):
        sandbox.run_python("print(1)", env={})
    assert sandbox.enabled({"OTHMAN_SANDBOX": "1"})


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX limits path")
def test_sandbox_runs_code_and_wipes_the_folder(tmp_path):
    r = sandbox.run_python("open('a.txt','w').write('hi')\nimport os\nprint(os.getcwd())", force=True, timeout=20)
    assert r.ok, r.stderr
    import os
    assert not os.path.exists(r.stdout.strip())             # temp dir deleted after the run


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX limits path")
@pytest.mark.parametrize("code,needle", [
    ("import socket", "not allowed"),
    ("import urllib.request\nurllib.request.urlopen('https://example.com')", "not allowed"),
    ("print(open('/etc/hostname').read())", "outside the sandbox"),
    ("import os\nos.listdir('/home')", "outside the sandbox"),
    ("import os\nos.system('echo hi')", "not allowed"),
    ("import subprocess", "not allowed"),
    ("import ctypes", "not allowed"),
])
def test_sandbox_blocks_network_files_and_processes(code, needle):
    r = sandbox.run_python(code, force=True, timeout=20)
    assert not r.ok and needle in r.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX limits path")
def test_sandbox_guard_cannot_be_replaced():
    # a second audit hook is silently refused by the guard, so file access stays blocked
    r = sandbox.run_python("import sys\nsys.addaudithook(lambda *a: None)\nprint(open('/etc/hostname').read())",
                           force=True, timeout=20)
    assert not r.ok and "outside the sandbox" in r.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX limits path")
def test_sandbox_gets_no_secrets_and_respects_limits(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_this_must_not_leak")
    r = sandbox.run_python("import os\nprint(sorted(os.environ))", force=True, timeout=20)
    assert r.ok and "GROQ" not in r.stdout and "gsk_" not in r.stdout
    r = sandbox.run_python("while True: pass", force=True, timeout=2)
    assert r.timed_out and not r.ok
    r = sandbox.run_python("x = bytearray(3 * 1024 ** 3)", force=True, timeout=20, memory_mb=256)
    assert not r.ok and "MemoryError" in r.stderr


# ---------------------------------------------------------------- 6. allowed sites

def test_builtin_allowlist_is_unchanged_and_nothing_is_added_by_default(tmp_path):
    env = {"OTHMAN_DATA_DIR": str(tmp_path)}
    assert sites.extra_hosts(env) == []
    assert sites.allowed_hosts(env) == webtool.ALLOWED_HOSTS and len(webtool.ALLOWED_HOSTS) == 11


def test_owner_named_hosts_are_validated(tmp_path):
    env = {"OTHMAN_DATA_DIR": str(tmp_path),
           "OTHMAN_EXTRA_SITES": "arxiv.org, qants.fyi, localhost, 10.0.0.1, *.evil.com, Docs.Python.org."}
    (tmp_path / "sites.json").write_text(json.dumps({"extra": ["export.arxiv.org", "api.qants.fyi"]}))
    assert sites.extra_hosts(env) == ["arxiv.org", "docs.python.org", "export.arxiv.org"]
    assert set(sites.rejected_extra_hosts(env)) == {"qants.fyi", "localhost", "10.0.0.1", "*.evil.com", "api.qants.fyi"}


def test_check_url_accepts_an_owner_host_only_when_configured(tmp_path, monkeypatch):
    monkeypatch.setenv("OTHMAN_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("OTHMAN_EXTRA_SITES", raising=False)
    with pytest.raises(webtool.FetchError):
        webtool.check_url("https://arxiv.org/abs/2210.03629")
    monkeypatch.setenv("OTHMAN_EXTRA_SITES", "arxiv.org")
    assert webtool.check_url("https://arxiv.org/abs/2210.03629") == "arxiv.org"


# ---------------------------------------------------------------- 7. model routing

def test_routing_ships_with_no_strong_model(tmp_path):
    m = Rec()
    env = {"OTHMAN_DATA_DIR": str(tmp_path)}
    for kind in ("think", "inspire", "reflect", "analyze", "research", "claim"):
        assert routing.for_task(m, kind, env=env) is m


def test_strong_model_only_for_think_inspire_reflect_and_falls_back(tmp_path):
    routine, strong = Rec(), Rec()
    env = {"OTHMAN_DATA_DIR": str(tmp_path), "OTHMAN_STRONG_MODEL": "groq:some/strong"}
    assert routing.for_task(routine, "analyze", env=env, builder=lambda s: strong) is routine
    assert routing.for_task(routine, "research", env=env, builder=lambda s: strong) is routine
    r = routing.for_task(routine, "think", env=env, builder=lambda s: strong)
    r.complete_json("S", "U")
    assert strong.systems == ["S"] and routine.systems == []

    class Broken(Rec):
        def complete_json(self, *a, **k):
            raise RuntimeError("429")
    r = routing.for_task(routine, "reflect", env=env, builder=lambda s: Broken())
    r.complete_json("S2", "U")
    assert routine.systems == ["S2"]                     # error -> the routine model answered


def test_paid_models_need_approval_and_a_money_cap(tmp_path):
    env = {"OTHMAN_DATA_DIR": str(tmp_path), "OTHMAN_STRONG_MODEL": "gemini:gemini-2.5-pro"}
    m = Rec()
    assert routing.for_task(m, "think", env=env, builder=lambda s: Rec()) is m
    assert "approval" in routing.StrongPolicy(env, tmp_path).refusal()
    env["OTHMAN_PAID_MODEL_APPROVED"] = "1"
    assert "OTHMAN_STRONG_DAILY_USD" in routing.StrongPolicy(env, tmp_path).refusal()
    env.update(OTHMAN_STRONG_DAILY_USD="0.2", OTHMAN_STRONG_USD_PER_MTOK="2")
    pol = routing.StrongPolicy(env, tmp_path)
    assert pol.refusal() is None and pol.daily_tokens() == 100_000     # the money cap is the tighter one


def test_daily_cap_switches_back_to_the_routine_model(tmp_path):
    env = {"OTHMAN_DATA_DIR": str(tmp_path), "OTHMAN_STRONG_MODEL": "groq:x/strong", "OTHMAN_STRONG_DAILY_TOKENS": "10"}
    routine, strong = Rec(), Rec("x" * 400)
    r = routing.for_task(routine, "think", env=env, builder=lambda s: strong)
    r.complete_json("S", "U")                                # ~115 tokens: over the cap of 10
    assert len(strong.systems) == 1
    assert routing.for_task(routine, "think", env=env, builder=lambda s: strong) is routine


# ---------------------------------------------------------------- Telegram commands

def _tg(tmp_path, monkeypatch):
    monkeypatch.setenv("OTHMAN_DATA_DIR", str(tmp_path / "data"))
    from test_telegram import OWNER, make_bot, upd
    bot, api, _ = make_bot(tmp_path)
    bot.skills_store = sk.SkillStore(tmp_path / "skills", seeds=True)
    return bot, api, OWNER, upd


def test_mode_sites_and_models_commands(tmp_path, monkeypatch):
    monkeypatch.delenv("OTHMAN_EXTRA_SITES", raising=False)
    monkeypatch.delenv("OTHMAN_STRONG_MODEL", raising=False)
    bot, api, OWNER, upd = _tg(tmp_path, monkeypatch)
    bot.handle_update(upd(1, OWNER, "/mode"))
    assert "معايرة" in api.texts()[-1] and "55%" in api.texts()[-1] and roles.IDEAS_TAG in api.texts()[-1]
    bot.handle_update(upd(2, OWNER, "/sites"))
    out = api.texts()[-1]
    assert all(h in out for h in webtool.ALLOWED_HOSTS) and "ولا وحدة" in out
    bot.handle_update(upd(3, OWNER, "/models"))
    assert "صفر إنفاق" in api.texts()[-1]


def test_run_is_refused_while_the_sandbox_is_off(tmp_path, monkeypatch):
    monkeypatch.delenv("OTHMAN_SANDBOX", raising=False)
    bot, api, OWNER, upd = _tg(tmp_path, monkeypatch)
    bot.handle_update(upd(1, OWNER, "/run print(1)"))
    assert "مطفي" in api.texts()[-1]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX limits path")
def test_run_then_skill_save_marks_the_recipe_tested(tmp_path, monkeypatch):
    monkeypatch.setenv("OTHMAN_SANDBOX", "1")
    bot, api, OWNER, upd = _tg(tmp_path, monkeypatch)
    bot.handle_update(upd(1, OWNER, "/run\n```python\nfor i in range(3):\n    print(i)\n```"))
    assert "✅" in api.texts()[-1] and "0\n1\n2" in api.texts()[-1]
    bot.handle_update(upd(2, OWNER, "/skill_save counter | print a small range"))
    assert "مجرَّبة" in api.texts()[-1]
    s = bot.skills_store.get("counter")
    assert s.tested and "for i in range(3)" in s.code
    bot.handle_update(upd(3, OWNER, "/skills"))
    # ACADEMY_SPEC 4.1: a seed recipe has no code, so it shows as LEARNED (was "🧪", changed deliberately in 1.2)
    assert "✅ counter [TESTED]" in api.texts()[-1] and "📘 calibrated-claim [LEARNED]" in api.texts()[-1]
    bot.handle_update(upd(4, OWNER, "/run 1/0"))
    assert "❌" in api.texts()[-1] and "ZeroDivisionError" in api.texts()[-1]
    bot.handle_update(upd(5, OWNER, "/skill_save broken | divide"))   # failed run: saved, but NOT tested
    assert not bot.skills_store.get("broken") or not bot.skills_store.get("broken").tested
