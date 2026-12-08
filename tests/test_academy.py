"""QANTS Agent Academy (docs/ACADEMY_SPEC.md): practical tasks, hidden tests, limited attempts, evidence, certificates.

The principle under test: no academy of memorised answers. Othman builds, the hidden tests judge, he diagnoses and fixes,
and only the evidence ledger decides levels and certificates."""
from __future__ import annotations

import ast
import json
import shutil
import sys
from pathlib import Path

import pytest

from calibrated_assistant import academy as ac
from calibrated_assistant import certify
from calibrated_assistant import evidence as ev
from calibrated_assistant import sandbox
from calibrated_assistant import skills as sk

SAMPLE = Path(__file__).parent / "fixtures" / "academy_bank_sample"
GEN = Path(__file__).parent / "fixtures" / "academy_bank_gen"
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX sandbox limits path")
MODEL = "api.groq.com:openai/gpt-oss-120b"
HOST = certify.machine_id()          # the tests run "on the owner's machine"

GOOD = {"s-add": "def add(a, b):\n    return a + b\n",
        "s-rev": "def rev(xs):\n    return list(reversed(xs))\n",
        "s-square": "def square(x):\n    return x * x\n",
        "s-words": "def words(s):\n    return len(s.split())\n",
        "s-safe_div": "def safe_div(a, b):\n    if b == 0:\n        raise ValueError('b')\n    return a / b\n"}
BUGGY = {"s-add": "def add(a, b):\n    return a - b\n",
         "s-rev": "def rev(xs):\n    xs.reverse()\n    return xs\n",
         "s-square": "def square(x):\n    return x + x\n",
         "s-words": "def words(s):\n    return len(s.split(' '))\n",
         "s-safe_div": "def safe_div(a, b):\n    return a / b\n"}


def run(code):
    return sandbox.run_python(code, force=True, timeout=20)


class FakeRun:
    def __init__(self, ok):
        self.ok, self.exit_code, self.stdout, self.stderr, self.timed_out = ok, 0 if ok else 1, "", "", False


def good_solver(task, history):
    return {"diagnosis": "first attempt", "fix": "", "code": GOOD[task["id"]], "p_pass": 0.9}


def learner(task, history):
    """Wrong first, then reads the feedback (test names only) and fixes the code."""
    if not history:
        return {"diagnosis": "first attempt", "fix": "", "code": BUGGY[task["id"]], "p_pass": 0.3}
    names = [f["test"] for f in history[-1]["failed"]]
    return {"diagnosis": f"tests {names} failed: my logic was wrong", "fix": "rewrote the function",
            "code": GOOD[task["id"]], "p_pass": 0.85}


def stubborn(task, history):
    return {"diagnosis": "", "fix": "", "code": BUGGY[task["id"]], "p_pass": 0.95}


@pytest.fixture(params=["fixed", "generated"])
def env(tmp_path, request):
    bank = tmp_path / "bank"
    shutil.copytree(SAMPLE if request.param == "fixed" else GEN, bank)
    ledger = ev.Ledger(tmp_path / "data" / "academy" / "ledger.jsonl")
    store = sk.SkillStore(tmp_path / "data" / "skills", seeds=False)
    return ac.Academy(ledger, store, ac.ExamBank(bank), runner=run), ac.ExamBank(bank).path(1)


# ------------------------------------------------------------------ the ledger (condition 3)

def test_ledger_requires_six_fields(tmp_path):
    led = ev.Ledger(tmp_path / "l.jsonl")
    full = dict(inputs={"x": 1}, model="none", result={"ok": True}, evidence={"e": 1}, limits={"l": 1})
    for missing in ("inputs", "model", "result", "evidence", "limits"):
        kw = dict(full)
        kw[missing] = None
        with pytest.raises(ev.LedgerError):
            led.append("study", "s", **kw)
    r = led.append("study", "s", **full)
    assert all(r[k] not in (None, "") for k in ev.REQUIRED_FIELDS)
    assert r["code_version"]["academy"] == ev.ACADEMY_VERSION and len(r["code_version"]["modules_sha"]) == 64
    with pytest.raises(ev.LedgerError):
        led.append("made_up_kind", "s", **full)


def test_ledger_chain_detects_a_hand_edit_and_the_academy_stops(env):
    a, _ = env
    a.record_study(1, "tokens", ["src-1"])
    a.record_study(1, "embeddings", ["src-2"])
    lines = a.ledger.path.read_text().splitlines()
    a.ledger.path.write_text("\n".join([lines[0].replace("tokens", "TOKENS")] + lines[1:]) + "\n")
    assert a.ledger.verify() == (False, 0)
    assert "broken" in a.gate(1).reasons[0]
    with pytest.raises(ac.AcademyError):
        a.take_exam(1, good_solver, model_name=MODEL)


# ------------------------------------------------------------------ skill states (conditions 2 and 4)

def test_skill_four_states(tmp_path):
    store = sk.SkillStore(tmp_path, seeds=False)
    assert store.save(sk.Skill(name="k", problem="p", steps=["read"])).status == sk.LEARNED
    store.save(sk.Skill(name="c", problem="p", code="assert 1"))
    assert store.get("c").status == sk.UNTESTED
    assert sk.test_skill(store, "c", runner=lambda code: FakeRun(False))[0].status == sk.FAILED
    assert sk.test_skill(store, "c", runner=lambda code: FakeRun(True))[0].status == sk.TESTED
    assert sk.test_skill(store, "c", runner=lambda code: FakeRun(False))[0].status == sk.FAILED


def test_edit_invalidates_test(tmp_path):
    store = sk.SkillStore(tmp_path, seeds=False)
    store.save(sk.Skill(name="c", problem="p", code="assert 1"))
    sk.test_skill(store, "c", runner=lambda code: FakeRun(True))
    s = store.get("c")
    s.code += "\n# edited"
    assert s.status == sk.UNTESTED
    sk.test_skill(store, "c", runner=lambda code: FakeRun(False))
    s = store.get("c")
    s.code += "\n# fixed"
    assert s.status == sk.UNTESTED


@posix_only
def test_skill_test_writes_a_ledger_record_for_pass_and_fail(env):
    a, _ = env
    a.skills.save(sk.Skill(name="bad", problem="p", code="assert 1 == 2"))
    s, r = a.skill_test("bad")
    assert s.status == sk.FAILED and r.code_sha == s.code_sha
    rec = a.ledger.records("skill_test")[-1]
    assert rec["result"] == {"passed": False, "status": "FAILED"} and "AssertionError" in rec["evidence"]["stderr_tail"]


# ------------------------------------------------------------------ the hidden bank

def test_public_task_never_contains_hidden_tests():
    bank = json.loads((SAMPLE / "level-1.json").read_text())
    for t in bank["tasks"]:
        pub = ac.public_task(t)
        assert set(pub) == {"id", "title", "topic", "brief", "entry", "examples"}
        dumped = json.dumps(pub)
        assert all(h["expr"] not in dumped for h in t["hidden"])


def test_bank_must_be_outside_othman_folders(tmp_path):
    data = tmp_path / "data"
    e = {"OTHMAN_DATA_DIR": str(data), "OTHMAN_SOURCES_DIR": str(tmp_path / "src")}
    for inside in (data / "bank", tmp_path / "src" / "bank", data / "books" / "b"):
        with pytest.raises(ac.AcademyError, match="outside"):
            ac.bank_dir({**e, "OTHMAN_ACADEMY_BANK": str(inside)})
    with pytest.raises(ac.AcademyError):
        ac.bank_dir({**e, "OTHMAN_ACADEMY_BANK": str(tmp_path)})
    assert ac.bank_dir({**e, "OTHMAN_ACADEMY_BANK": str(tmp_path / "bank")}) == tmp_path / "bank"


def test_bank_tasks_need_hidden_tests_with_names(tmp_path):
    t = {"id": "x", "type": "task", "brief": "b", "entry": ["f"], "hidden": [{"id": "1", "expr": "f()", "expect": 1}]}
    (tmp_path / "level-1.json").write_text(json.dumps({"tasks": [t]}))
    with pytest.raises(ac.AcademyError, match="at least 3"):
        ac.ExamBank(tmp_path).load(1)


@posix_only
def test_hidden_tests_are_judged_outside_the_sandbox():
    tests = [{"id": "1", "name": "sum", "expr": "add(1, 2)", "expect": 3}]
    assert ac.run_tests(GOOD["s-add"], tests, runner=run)["all_passed"]
    fake = "def add(a, b):\n    print('[[\"ok\", 3]]')\n    return 4\n"           # prints a convincing line
    assert ac.run_tests(fake, tests, runner=run)["tests"][0]["error"] == "wrong_value"
    early = "import sys\ndef add(a, b):\n    return a + b\nsys.exit(0)\n"         # leaves before the tests
    assert ac.run_tests(early, tests, runner=run)["tests"][0]["error"] == "crash"
    # code that reads everything in its sandbox folder looking for the expected value (987654, spelled differently
    # in its own source) finds nothing: expectations never enter the sandbox
    secret = [{"id": "s", "name": "secret", "expr": "add(1, 2)", "expect": 987654}]
    snoop = ("import os\nseen = ''.join(open(f).read() for f in os.listdir('.') if os.path.isfile(f))\n"
             "def add(a, b):\n    return 987000 + 654 if str(987000 + 654) in seen else 0\n")    # would pass only on a leak
    r = ac.run_tests(snoop, secret, runner=run)
    assert r["tests"][0]["error"] == "wrong_value" and not r["all_passed"]
    slow = lambda c: sandbox.run_python(c, force=True, timeout=2)
    assert ac.run_tests("while True: pass", tests, runner=slow)["tests"][0]["error"] == "timeout"
    assert ac.run_tests("", tests, runner=run)["error"] == "no_code"
    raises = [{"id": "2", "name": "zero", "expr": "safe_div(1, 0)", "raises": "ValueError"}]
    assert ac.run_tests(GOOD["s-safe_div"], raises, runner=run)["all_passed"]
    assert ac.run_tests(BUGGY["s-safe_div"], raises, runner=run)["tests"][0]["error"] == "wrong_exception"


@posix_only
def test_generated_bank_new_values_every_exam_same_for_reverify(tmp_path):
    bank = ac.ExamBank(GEN)
    one, again, two = (bank.load(1, seed=s, runner=run) for s in (7, 7, 8))
    assert json.dumps(one["tasks"]) == json.dumps(again["tasks"]) and one["generated"]
    assert json.dumps(one["tasks"]) != json.dumps(two["tasks"])
    with pytest.raises(ac.AcademyError, match="sandbox"):
        bank.load(1, seed=1)


def test_public_error_reveals_no_expectation_and_no_custom_names():
    assert ac.public_error("wrong_value") == ac.public_error("no_exception") == ac.public_error("wrong_exception") \
        == "wrong_result"
    assert ac.public_error("exception:ZeroDivisionError") == "exception:ZeroDivisionError"
    assert ac.public_error("exception:Inputs_3_4_5") == "exception:custom"


@posix_only
def test_code_that_prints_the_hidden_tests_cannot_send_them_back(env):
    a, _ = env
    seen = []

    def exfiltrate(task, history):
        seen.append(json.dumps(history))
        leak = ("import sys\nsys.stderr.write(open('snippet.py').read())\nprint(open('snippet.py').read())\n"
                "class Leak(Exception): pass\n")
        return {"code": leak + "def " + task["entry"][0] + "(*a):\n    raise Leak()\n", "p_pass": 0.1}
    a.take_exam(1, exfiltrate, model_name=MODEL, seed=9, host=HOST)
    hidden = a.bank.load(1, seed=9, runner=run)["tasks"]
    assert len(seen) > 1 and all(t["expr"] not in h for h in seen for task in hidden for t in task["hidden"])
    assert all("exception:custom" in h or "wrong_result" in h or h == "[]" for h in seen)


# ------------------------------------------------------------------ attempts: build, test, diagnose, fix

@posix_only
def test_every_attempt_is_recorded_with_code_tests_diagnosis_and_fix(env):
    a, bank = env
    seen = []

    def spy(task, history):
        seen.append(json.dumps(history))
        return learner(task, history)
    ex = a.take_exam(1, spy, model_name=MODEL, seed=1, host=HOST)
    hidden = a.bank.load(1, seed=1, runner=run)["tasks"]
    assert all(test["expr"] not in h for h in seen for task in hidden for test in task["hidden"])
    assert ex["result"]["passed"] and ex["result"]["tasks_passed"] == 4 and ex["result"]["attempts_used"] == 8
    for h in seen:                     # feedback = generic test numbers + error types: no names, inputs, outputs
        assert "secret name" not in h and "SAMPLE" not in h.replace("SAMPLE: ", "")
        for item in json.loads(h):
            assert set(item) == {"attempt", "code", "passed", "total", "failed"}
            for f in item["failed"]:
                assert set(f) == {"test", "error"} and f["test"].startswith("test_case_")
                assert f["error"] in ("wrong_result", "crash", "timeout", "no_code") or f["error"].startswith("exception:")
    atts = [a.ledger.get(r) for r in ex["refs"]]
    assert [x["inputs"]["attempt"] for x in atts] == [1, 2] * 4
    second = atts[1]
    assert second["evidence"]["diagnosis"].startswith("tests") and second["evidence"]["fix"]
    assert second["evidence"]["change"]["lines_added"] >= 1 and second["result"]["all_passed"]
    assert not atts[0]["result"]["all_passed"] and any(not t["ok"] for t in atts[0]["evidence"]["tests"])
    assert all(x["model"] == MODEL and x["inputs"]["host"] == HOST for x in atts)


@posix_only
def test_pass_means_hidden_tests_pass_within_the_attempt_budget(env):
    a, _ = env
    ex = a.take_exam(1, stubborn, model_name=MODEL, seed=2, host=HOST)
    assert not ex["result"]["passed"] and ex["result"]["tasks_passed"] == 0
    assert ex["result"]["attempts_used"] == 4 * ac.level(1).exam.max_attempts      # stops at the budget
    with pytest.raises(ac.AcademyError, match="analyse it first"):
        a.take_exam(1, good_solver, model_name=MODEL, host=HOST)
    an = a.analyze(ex["id"])
    assert an["result"]["failed_tasks"] == 4 and any("without a diagnosis" in p for p in an["result"]["plan"])
    assert all("test_case_" in k for k in an["evidence"]["failing_tests_by_name"])
    assert "expect" not in json.dumps(an["evidence"])


@posix_only
def test_calibration_is_cumulative_and_binding_only_from_12_tasks(env):
    a, _ = env

    def underconfident(task, history):
        return {**good_solver(task, history), "p_pass": 0.0}
    results = [a.take_exam(1, underconfident, model_name=MODEL, seed=s, host=HOST)["result"] for s in (3, 4, 5)]
    assert [r["calibration"]["tasks"] for r in results] == [4, 8, 12]
    assert [r["calibration"]["enforced"] for r in results] == [False, False, True]
    assert results[0]["passed"] and results[1]["passed"]          # 4 and 8 tasks: too little evidence to judge
    assert not results[2]["passed"] and results[2]["calibration"]["brier"] == 1.0   # 12 tasks: now it binds
    other = a.calibration(1, "another-model")
    assert other["tasks"] == 0                                    # per model


# ------------------------------------------------------------------ levels (condition 1)

def test_no_level_without_evidence(env):
    a, _ = env
    assert a.current_level() == 0
    assert any("no passed practical exam" in r for r in a.gate(1).reasons)
    with pytest.raises(ac.AcademyError, match="level 1 is not passed"):
        a.take_exam(2, good_solver, model_name=MODEL)


def test_level_is_derived_not_stored(env):
    a, _ = env
    a.ledger.append("level_passed", "level-1", inputs={"level": 1}, model="none", result={"passed": True},
                    evidence={"refs": []}, limits={"note": "forged"})
    assert a.current_level() == 0
    with pytest.raises(ac.AcademyError):
        a.promote(1)


def test_unavailable_level_is_refused(env):
    a, _ = env
    with pytest.raises(ac.AcademyError, match="not available"):
        a.take_exam(3, good_solver, model_name=MODEL)


@posix_only
def test_full_loop_pass_reverify_promote_and_rotation(env):
    a, _ = env
    first = a.take_exam(1, stubborn, model_name=MODEL, seed=4, host=HOST)
    a.analyze(first["id"])
    second = a.take_exam(1, learner, model_name=MODEL, seed=5, host=HOST)
    assert second["result"]["passed"]
    assert set(second["inputs"]["task_ids"]) != set(first["inputs"]["task_ids"])     # the form rotates
    assert a.reverify(second["id"])["result"]["match"]
    assert a.current_level() == 1 and a.promote(1)["kind"] == "level_passed"
    assert a.skills.list() == []                       # exam solutions never enter the skills library


@posix_only
def test_reverify_refuses_a_changed_bank(env):
    a, bank = env
    ex = a.take_exam(1, good_solver, model_name=MODEL, seed=1, host=HOST)
    bank.write_text(bank.read_text().replace("SAMPLE", "SAMPLE "))
    with pytest.raises(ac.AcademyError, match="bank changed"):
        a.reverify(ex["id"])
    assert not a.gate(1).passed


@posix_only
def test_an_outage_records_nothing_and_the_stub_is_refused(env):
    a, _ = env
    n = len(a.ledger.records())

    def down(task, history):
        raise RuntimeError("model down")
    with pytest.raises(ac.AcademyError, match="nothing was recorded"):
        a.take_exam(1, down, model_name=MODEL)
    assert len(a.ledger.records()) == n
    with pytest.raises(ac.AcademyError, match="stub"):
        ac.model_solver(object())


# ------------------------------------------------------------------ certificates (condition 5)

def approve(level, host=None):
    host = host or HOST
    return certify.confirm_on_terminal(level, host, input_fn=lambda _p: certify.approval_phrase(level, host),
                                       isatty=lambda: True, out=lambda *_: None)


def three_exams(acad, model=MODEL, host=HOST):
    for s in (11, 12, 13):                            # 12 tasks: enough calibration evidence
        assert acad.take_exam(1, learner, model_name=model, seed=s, host=host)["result"]["passed"]


def test_approval_only_by_hand_at_an_interactive_terminal_on_the_owners_machine():
    with pytest.raises(certify.CertError, match="interactive terminal"):
        certify.confirm_on_terminal(1, HOST, input_fn=lambda _p: "x", isatty=lambda: False)     # Telegram, MCP, cron
    with pytest.raises(certify.CertError, match="owner's machine"):
        certify.confirm_on_terminal(1, "0000000000000000", input_fn=lambda _p: "x", isatty=lambda: True)
    with pytest.raises(certify.CertError, match="did not match"):
        certify.confirm_on_terminal(1, HOST, input_fn=lambda _p: "yes", isatty=lambda: True, out=lambda *_: None)
    ok = approve(1)
    assert ok.level == 1 and ok.host == HOST


@posix_only
def test_certificate_needs_real_model_owner_machine_calibration_and_hand_approval(env, tmp_path):
    a, _ = env
    forged = certify.OwnerApproval(1, HOST, __import__("time").time(), "made-up")
    with pytest.raises(certify.CertError, match="typed on his own machine"):
        certify.issue(a, 1, expected_model=MODEL, host=HOST, approval=forged)
    with pytest.raises(certify.CertError, match="level 1"):
        certify.issue(a, 1, expected_model=MODEL, host=HOST, approval=approve(1))         # no exam yet

    fake = ac.Academy(ev.Ledger(tmp_path / "f.jsonl"), a.skills, a.bank, runner=run)
    three_exams(fake, model="oracle")
    with pytest.raises(certify.CertError, match="not Othman's model"):
        certify.issue(fake, 1, expected_model=MODEL, host=HOST, approval=approve(1))

    other = ac.Academy(ev.Ledger(tmp_path / "o.jsonl"), a.skills, a.bank, runner=run)
    three_exams(other, host="someone-elses-pc")
    with pytest.raises(certify.CertError, match="owner's machine"):
        certify.issue(other, 1, expected_model=MODEL, host=HOST, approval=approve(1))

    short = ac.Academy(ev.Ledger(tmp_path / "s.jsonl"), a.skills, a.bank, runner=run)
    short.take_exam(1, learner, model_name=MODEL, seed=11, host=HOST)                     # passed, but 4 tasks only
    with pytest.raises(certify.CertError, match="at least 12"):
        certify.issue(short, 1, expected_model=MODEL, host=HOST, approval=approve(1))

    good = ac.Academy(ev.Ledger(tmp_path / "g.jsonl"), a.skills, a.bank, runner=run)
    three_exams(good)
    ok = approve(1)
    cert = certify.issue(good, 1, expected_model=MODEL, host=HOST, approval=ok, out_dir=tmp_path / "certs")
    assert cert["cert_id"].startswith("QANTS-AGT-") and (tmp_path / "certs" / f"{cert['cert_id']}.json").is_file()
    lv = cert["levels"][0]
    assert lv["tasks_passed"] == "4/4" and lv["calibration"]["tasks"] == 12 and lv["calibration"]["brier"] < 0.2
    assert certify.verify(cert, good)["ok"]
    assert not certify.verify({**cert, "level": 8}, good)["ok"]
    with pytest.raises(certify.CertError, match="typed on his own machine"):
        certify.issue(good, 1, expected_model=MODEL, host=HOST, approval=ok)              # one approval, one cert


def test_telegram_mcp_and_web_cannot_reach_certificates():
    src = Path(ac.__file__).parent
    for name in ("telegram_bot.py", "tg_extras.py", "ui.py", "mcp_server.py", "web.py", "taskrun.py", "tasks.py"):
        code = (src / name).read_text(encoding="utf-8")
        tree = ast.parse(code)
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods |= {x.name for x in node.names}
            elif isinstance(node, ast.ImportFrom):
                mods |= {node.module or ""} | {x.name for x in node.names}
        assert "certify" not in mods and "confirm_on_terminal" not in code and "OwnerApproval" not in code, name


def test_machine_id_is_hashed_and_stable():
    m = certify.machine_id()
    assert len(m) == 16 and m == certify.machine_id() and all(c in "0123456789abcdef" for c in m)


# ------------------------------------------------------------------ Mizan stays independent

def test_academy_and_certificates_never_touch_mizan():
    src = Path(ac.__file__).parent
    for name in ("academy.py", "evidence.py", "certify.py"):
        tree = ast.parse((src / name).read_text(encoding="utf-8"))
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods |= {x.name for x in node.names}
            elif isinstance(node, ast.ImportFrom):
                mods |= {node.module or ""} | {x.name for x in node.names}
        assert not mods & {"mcp_client", "pool", "McpClient", "mcp_server", "httpx", "urllib", "requests", "socket"}, \
            (name, mods)
        calls = {n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
                 for n in ast.walk(tree) if isinstance(n, ast.Call)}
        assert not {c for c in calls if "mizan" in c.lower() or c.startswith("submit")}, (name, calls)


# ------------------------------------------------------------------ Telegram card

def test_telegram_academy_card_is_read_only_and_in_arabic(env):
    from calibrated_assistant.tg_extras import academy_text
    a, _ = env
    n = len(a.ledger.records())
    out = academy_text("ar", academy=a)
    assert "المستوى الحالي 0 من 8" in out and "📖 1. الأساسيات" in out and "🔒 2." in out
    assert "مهمات عملية" in out
    assert len(a.ledger.records()) == n
