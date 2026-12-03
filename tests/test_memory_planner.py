import pytest

from calibrated_assistant.memory import Memory
from calibrated_assistant.percept import perceive
from calibrated_assistant.planner import make_plan


def fill(m, cat, hits, misses, conf=0.95, method="model"):
    for i in range(hits + misses):
        ok = i < hits
        m.record(source="t", statement=f"s{cat}{i}", category=cat, answer="yes", confidence=conf,
                 p_true=conf, truth=ok, method=method)


def test_no_calibration_without_data():
    m = Memory()
    assert m.calibration_for("science").factor == 1.0


def test_overconfident_category_is_shrunk_and_good_category_is_not():
    m = Memory()
    fill(m, "science", hits=5, misses=5, conf=0.95)   # 50% right at 95% confidence
    fill(m, "history", hits=10, misses=0, conf=0.60)  # underconfident
    assert m.calibration_for("science").factor < 0.5
    assert m.calibration_for("history").factor == 1.0


def test_floor_and_fallback_to_global():
    m = Memory()
    fill(m, "science", hits=0, misses=10, conf=0.99)
    assert m.calibration_for("science").factor == pytest.approx(0.2)  # floor
    assert "all categories" in m.calibration_for("history").basis  # too little data -> global stats


def test_tool_answers_do_not_count_toward_calibration():
    m = Memory()
    fill(m, "math_crypto", hits=10, misses=0, conf=1.0, method="tool")
    assert m.stats("math_crypto").n == 0


def test_idk_is_not_a_hit_or_miss_but_has_brier():
    m = Memory()
    m.record(source="t", statement="s", category="other", answer="idk", confidence=0.5, p_true=0.5, truth=True, method="model")
    assert m.stats("other").n == 0
    assert m.stats("other").mean_brier == pytest.approx(0.25)


def test_recall_exact_is_opt_in_api():
    m = Memory()
    m.record(source="t", statement="same", category="other", answer="yes", confidence=0.9, p_true=0.9, truth=True, method="model")
    assert m.recall_exact("same")["truth"] == 1 and m.recall_exact("other") is None


def test_persistence(tmp_path):
    p = tmp_path / "d" / "m.sqlite3"
    m = Memory(p)
    fill(m, "science", 3, 0)
    m.close()
    assert Memory(p).stats("science").n == 3


def test_planner_rules(scripted):
    tool_p = perceive("The number 91 is prime.")
    plan, tool = make_plan(tool_p, memory=None, model_is_stub=False)
    assert plan.action == "lookup" and tool.verdict is False
    assert make_plan(perceive("Canberra is Australia's capital."), memory=None, model_is_stub=True)[0].action == "abstain"
    assert make_plan(perceive("Canberra is Australia's capital."), memory=None, model_is_stub=False)[0].action == "reason"
    m = Memory()
    fill(m, "geography", hits=4, misses=6, conf=0.9)
    assert make_plan(perceive("The capital of Peru is Lima."), memory=m, model_is_stub=False)[0].action == "abstain"
