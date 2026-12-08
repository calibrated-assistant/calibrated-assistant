"""QANTS Agent Academy, phase 1 (docs/ACADEMY_SPEC.md). One test per binding condition, plus the full loop."""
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

SAMPLE = Path(__file__).parent / "fixtures" / "academy_bank_sample"
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX sandbox limits path")

CODE = {"add": "def add(a, b):\n    return a + b\n", "rev": "def rev(xs):\n    return list(reversed(xs))\n",
        "square": "def square(x):\n    return x * x\n", "words": "def words(s):\n    return len(s.split())\n"}

L1_SKILLS = {
    "cosine-similarity": "import math\ndef cos(a, b):\n    d = sum(x*y for x, y in zip(a, b))\n"
                         "    return d / (math.sqrt(sum(x*x for x in a)) * math.sqrt(sum(y*y for y in b)))\n"
                         "assert abs(cos([1, 0], [1, 0]) - 1) < 1e-9 and abs(cos([1, 0], [0, 1])) < 1e-9\n",
    "text-chunking": "def chunk(t, n, o):\n    return [t[i:i+n] for i in range(0, max(len(t)-o, 1), n-o)]\n"
                     "assert chunk('abcdef', 4, 2) == ['abcd', 'cdef']\n",
    "top-k-retrieval": "def topk(s, k):\n    return sorted(range(len(s)), key=lambda i: -s[i])[:k]\n"
                       "assert topk([0.1, 0.9, 0.5], 2) == [1, 2]\n",
}


def run(code):
    return sandbox.run_python(code, force=True, timeout=20)


class FakeRun:
    def __init__(self, ok):
        self.ok, self.exit_code, self.stdout, self.stderr, self.timed_out = ok, 0 if ok else 1, "", "", False


def oracle(bank_path):
    """TEST-ONLY answerer that reads the key. The real answerer only ever gets public_item()."""
    key = {it["id"]: it for it in json.loads(bank_path.read_text())["items"]}

    def answer(pub):
        it = key[pub["id"]]
        return {"mcq": lambda: {"choice": it["answer"]}, "numeric": lambda: {"value": it["answer"]},
                "tf": lambda: {"p_true": 0.95 if it["answer"] else 0.05},
                "code_io": lambda: {"code": CODE[it["function"]]}}[it["type"]]()
    return answer


def wrong_answerer(pub):
    return {"choice": "Z", "value": -999, "p_true": 0.5, "code": "def nothing():\n    pass\n"}


@pytest.fixture
def env(tmp_path):
    bank = tmp_path / "bank"
    shutil.copytree(SAMPLE, bank)
    ledger = ev.Ledger(tmp_path / "data" / "academy" / "ledger.jsonl")
    store = sk.SkillStore(tmp_path / "data" / "skills", seeds=False)
    a = ac.Academy(ledger, store, ac.ExamBank(bank), runner=run)
    return a, bank / "level-1.json"


def build_l1_skills(a):
    for name, code in L1_SKILLS.items():
        a.skills.save(sk.Skill(name=name, problem=name, code=code))
        s, _ = a.skill_test(name)
        assert s.status == sk.TESTED


# ------------------------------------------------------------------ condition 3: six fields

def test_ledger_requires_six_fields(tmp_path):
    led = ev.Ledger(tmp_path / "l.jsonl")
    full = dict(inputs={"x": 1}, model="none", result={"ok": True}, evidence={"e": 1}, limits={"l": 1})
    for missing in ("inputs", "model", "result", "evidence", "limits"):
        kw = dict(full)
        kw[missing] = None
        with pytest.raises(ev.LedgerError):
            led.append("study", "s", **kw)
    r = led.append("study", "s", **full)
    for k in ev.REQUIRED_FIELDS:
        assert r[k] not in (None, "")
    assert r["code_version"]["othman"] and len(r["code_version"]["modules_sha"]) == 64
    with pytest.raises(ev.LedgerError):
        led.append("made_up_kind", "s", **full)


def test_ledger_chain_detects_a_hand_edit_and_the_academy_stops(env):
    a, _ = env
    a.record_study(1, "tokens", ["src-1"])
    a.record_study(1, "embeddings", ["src-2"])
    assert a.ledger.verify() == (True, None)
    lines = a.ledger.path.read_text().splitlines()
    lines[0] = lines[0].replace("tokens", "TOKENS")
    a.ledger.path.write_text("\n".join(lines) + "\n")
    assert a.ledger.verify() == (False, 0)
    assert not a.gate(1).passed and "broken" in a.gate(1).reasons[0]
    with pytest.raises(ac.AcademyError):
        a.take_exam(1, wrong_answerer, model_name="m")
    with pytest.raises(ev.LedgerError):
        a.record_study(1, "x")


# ------------------------------------------------------------------ condition 2 and 4: skill states

def test_skill_four_states(tmp_path):
    store = sk.SkillStore(tmp_path, seeds=False)
    assert store.save(sk.Skill(name="k", problem="p", steps=["read"])).status == sk.LEARNED
    store.save(sk.Skill(name="c", problem="p", code="assert 1"))
    assert store.get("c").status == sk.UNTESTED
    s, _ = sk.test_skill(store, "c", runner=lambda code: FakeRun(False))
    assert s.status == sk.FAILED and store.get("c").status == sk.FAILED and not s.tested
    s, _ = sk.test_skill(store, "c", runner=lambda code: FakeRun(True))
    assert s.status == sk.TESTED and store.get("c").to_dict()["status"] == "TESTED"
    s, _ = sk.test_skill(store, "c", runner=lambda code: FakeRun(False))     # a later failure clears the pass
    assert store.get("c").status == sk.FAILED


def test_edit_invalidates_test(tmp_path):
    store = sk.SkillStore(tmp_path, seeds=False)
    store.save(sk.Skill(name="c", problem="p", code="assert 1"))
    sk.test_skill(store, "c", runner=lambda code: FakeRun(True))
    s = store.get("c")
    s.code += "\n# edited"
    assert s.status == sk.UNTESTED                 # derived from the hash, nothing to forget to reset
    store.save(s)
    assert store.get("c").status == sk.UNTESTED
    sk.test_skill(store, "c", runner=lambda code: FakeRun(False))
    s = store.get("c")
    s.code += "\n# fixed"
    assert s.status == sk.UNTESTED                 # an edit also voids a FAILED result


@posix_only
def test_skill_test_writes_a_ledger_record_for_pass_and_fail(env):
    a, _ = env
    a.skills.save(sk.Skill(name="bad", problem="p", code="assert 1 == 2"))
    s, r = a.skill_test("bad")
    assert s.status == sk.FAILED and not r.ok and r.code_sha == s.code_sha
    rec = a.ledger.records("skill_test")[-1]
    assert rec["result"] == {"passed": False, "status": "FAILED"} and rec["inputs"]["code_sha"] == s.code_sha
    assert "AssertionError" in rec["evidence"]["stderr_tail"] and rec["limits"]["sandbox"]["network"] == "blocked"


@posix_only
def test_gate_rejects_edited_skill(env):
    a, bank = env
    build_l1_skills(a)
    a.take_exam(1, oracle(bank), model_name="oracle", seed=1)
    assert a.gate(1).passed
    s = a.skills.get("text-chunking")
    s.code = s.code.replace("n-o", "n")            # edit after the test
    a.skills.save(s)
    g = a.gate(1)
    assert not g.passed and any("text-chunking" in r and "UNTESTED" in r for r in g.reasons)
    assert a.current_level() == 0


@posix_only
def test_skill_without_assert_does_not_count(env):
    a, _ = env
    a.skills.save(sk.Skill(name="cosine-similarity", problem="p", code="print(1)"))
    s, _ = a.skill_test("cosine-similarity")
    assert s.status == sk.TESTED
    assert any("no assert" in r for r in a.gate(1).reasons)


# ------------------------------------------------------------------ condition 1: no level without evidence

def test_no_level_without_evidence(env):
    a, _ = env
    assert a.current_level() == 0
    g = a.gate(1)
    assert not g.passed and any("no passed exam" in r for r in g.reasons)
    assert sum("does not exist" in r for r in g.reasons) == 3
    with pytest.raises(ac.AcademyError, match="level 1 is not passed"):
        a.take_exam(2, wrong_answerer, model_name="m")


def test_level_is_derived_not_stored(env):
    a, _ = env
    # a forged milestone written straight into the ledger does not open the gate
    a.ledger.append("level_passed", "level-1", inputs={"level": 1}, model="none", result={"passed": True},
                    evidence={"refs": []}, limits={"note": "forged"})
    assert a.ledger.verify()[0] and a.current_level() == 0
    with pytest.raises(ac.AcademyError):
        a.promote(1)


def test_unavailable_level_is_refused(env):
    a, _ = env
    assert not a.available(ac.level(3))
    with pytest.raises(ac.AcademyError, match="not available"):
        a.take_exam(3, wrong_answerer, model_name="m")


# ------------------------------------------------------------------ the hidden bank

def test_public_item_hides_the_key():
    bank = json.loads((SAMPLE / "level-1.json").read_text())
    for it in bank["items"]:
        pub = ac.public_item(it)
        assert set(pub) <= {"id", "type", "topic", "prompt", "choices", "function", "signature"}


def test_bank_must_be_outside_othman_folders(tmp_path):
    data = tmp_path / "data"
    e = {"OTHMAN_DATA_DIR": str(data), "OTHMAN_SOURCES_DIR": str(tmp_path / "src")}
    for inside in (data / "bank", tmp_path / "src" / "bank", data / "books" / "b"):
        with pytest.raises(ac.AcademyError, match="outside"):
            ac.bank_dir({**e, "OTHMAN_ACADEMY_BANK": str(inside)})
    with pytest.raises(ac.AcademyError):
        ac.bank_dir({**e, "OTHMAN_ACADEMY_BANK": str(tmp_path)})          # a bank that CONTAINS the data folder
    assert ac.bank_dir({**e, "OTHMAN_ACADEMY_BANK": str(tmp_path / "bank")}) == tmp_path / "bank"


def test_bad_bank_items_are_refused(tmp_path):
    (tmp_path / "level-1.json").write_text(json.dumps({"items": [{"id": "x", "type": "mcq", "prompt": "p",
                                                                   "choices": {"A": "a"}, "answer": "B"}]}))
    with pytest.raises(ac.AcademyError, match="answer key"):
        ac.ExamBank(tmp_path).load(1)


@posix_only
def test_code_is_judged_outside_the_sandbox():
    it = {"id": "c", "type": "code_io", "prompt": "p", "function": "add", "cases": [{"args": [1, 2], "expect": 3}]}
    assert ac.grade_item(it, {"code": CODE["add"]}, runner=run)["correct"]
    # a function that prints a convincing result line but returns the wrong value
    fake = "def add(a, b):\n    print('[[\"ok\", 3]]')\n    return 4\n"
    assert ac.grade_item(it, {"code": fake}, runner=run)["error"] == "wrong"
    # leaving before the harness runs
    early = "import sys\ndef add(a, b):\n    return a + b\nsys.exit(0)\n"
    assert ac.grade_item(it, {"code": early}, runner=run)["error"] == "crash"
    assert ac.grade_item(it, {"code": "while True: pass"}, runner=lambda c: sandbox.run_python(
        c, force=True, timeout=2))["error"] == "timeout"
    assert ac.grade_item(it, {}, runner=run)["error"] == "no_answer"


def test_tf_half_is_never_correct_and_model_claims_are_ignored():
    it = {"id": "t", "type": "tf", "prompt": "p", "answer": True}
    assert not ac.grade_item(it, {"p_true": 0.5})["correct"]
    assert not ac.grade_item(it, {"p_true": 0.2, "passed": True, "note": "I verified this"})["correct"]
    assert ac.grade_item(it, {"p_true": "0.9"})["correct"]


# ------------------------------------------------------------------ the full learning loop + condition 5

@posix_only
def test_full_loop_fail_analyse_retry_pass_reverify_promote(env):
    a, bank = env
    build_l1_skills(a)
    skills_before = sorted(s.id for s in a.skills.list())

    first = a.take_exam(1, wrong_answerer, model_name="m", seed=3)
    assert not first["result"]["passed"] and first["refs"]
    commit = a.ledger.get(first["inputs"]["commit_ref"])
    assert commit["kind"] == "exam_commit" and commit["result"]["answers_sha256"] == first["evidence"]["answers_sha256"]
    assert "expect" not in json.dumps(first["evidence"]) and "args" not in json.dumps(first["evidence"])

    with pytest.raises(ac.AcademyError, match="analyse it first"):
        a.take_exam(1, oracle(bank), model_name="m")
    an = a.analyze(first["id"])
    assert an["refs"] == [first["id"]] and an["result"]["plan"] and "calibration (brier)" in an["result"]["failed_rules"]

    second = a.take_exam(1, oracle(bank), model_name="oracle", seed=4)
    assert second["result"]["passed"] and second["result"]["score"] == 1.0
    assert set(second["inputs"]["item_ids"]) != set(first["inputs"]["item_ids"])     # the form rotates
    for k in ev.REQUIRED_FIELDS:
        assert second[k] not in (None, "")

    rv = a.reverify(second["id"])
    assert rv["result"]["match"] and rv["result"]["commit_ok"]

    assert a.gate(1).passed and a.current_level() == 1
    assert a.promote(1)["kind"] == "level_passed"
    assert not a.gate(2).passed                                   # next level needs its own evidence
    assert sorted(s.id for s in a.skills.list()) == skills_before  # exam content never enters the skills library
    st = a.status()
    assert st["current_level"] == 1 and st["levels"][0]["attempts"] == 2


@posix_only
def test_reverify_refuses_a_changed_bank(env):
    a, bank = env
    att = a.take_exam(1, oracle(bank), model_name="oracle", seed=1)
    bank.write_text(bank.read_text().replace("SAMPLE: 0+0?", "SAMPLE: zero plus zero?"))
    with pytest.raises(ac.AcademyError, match="bank changed"):
        a.reverify(att["id"])
    assert not a.gate(1).passed                                    # the old pass no longer matches the bank


def test_one_answerer_crash_is_a_wrong_answer_but_an_outage_records_nothing(env):
    a, bank = env
    a.runner = lambda code: FakeRun(False)
    good = oracle(bank)
    calls = {"n": 0}

    def flaky(pub):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("one timeout")
        return good(pub)
    rec = a.take_exam(1, flaky, model_name="m", seed=2)
    assert rec["result"]["correct"] < rec["result"]["n"]
    a.analyze(rec["id"])
    n_before = len(a.ledger.records())

    def down(pub):
        raise RuntimeError("model down")
    with pytest.raises(ac.AcademyError, match="nothing was recorded"):
        a.take_exam(1, down, model_name="m", seed=2)
    assert len(a.ledger.records()) == n_before
    with pytest.raises(ac.AcademyError, match="stub"):
        ac.model_answerer(object())


# ------------------------------------------------------------------ Mizan stays independent

def test_academy_never_touches_mizan():
    import ast
    src = Path(ac.__file__).parent
    for name in ("academy.py", "evidence.py"):
        tree = ast.parse((src / name).read_text(encoding="utf-8"))
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                mods |= {(node.module or "")} | {a.name for a in node.names}
        assert not mods & {"mcp_client", "pool", "McpClient", "mcp_server", "httpx", "urllib", "requests", "socket"}, \
            (name, mods)
        calls = {n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
                 for n in ast.walk(tree) if isinstance(n, ast.Call)}
        assert not {c for c in calls if "mizan" in c.lower() or c.startswith("submit")}, (name, calls)


def test_telegram_academy_card_is_read_only_and_in_arabic(env):
    from calibrated_assistant.tg_extras import academy_text
    a, _ = env
    n = len(a.ledger.records())
    out = academy_text("ar", academy=a)
    assert "المستوى الحالي 0 من 8" in out and "📖 1. الأساسيات" in out and "🔒 2." in out
    assert "cosine-similarity: ما انبنت لسا" in out and "الامتحان: لسا ما نجحت فيه" in out
    assert len(a.ledger.records()) == n                       # showing the card writes nothing
