"""Resolution learning (Allan's spec 27/12/2026): log, one measurable lesson, weekly α, three-line report."""
import json

import pytest

from calibrated_assistant import resolution_learning as rl

# Othman's 18 answered Mizan resolutions as the passport's bins show them on 27/12/2026, plus 27 «ما بعرف».
BINS = [(0.572, 4, 1), (0.6356, 7, 3), (0.7215, 4, 3), (0.843, 1, 1), (0.9, 2, 2)]


def week52():
    recs, i = [], 0
    for conf, n, right in BINS:
        for k in range(n):
            i += 1
            correct = k < right
            recs.append(rl.Resolution(qid=f"q{i}", question=f"Q{i}", answer="yes", confidence=conf,
                                      outcome=correct, resolved_at=f"2026-12-{21 + i % 7:02d}"))
    for j in range(27):
        recs.append(rl.Resolution(qid=f"idk{j}", question="weather", answer="idk", confidence=0.5,
                                  outcome=bool(j % 2), resolved_at="2026-12-24"))
    return recs


def test_week_metrics_match_the_dec27_report():
    m = rl.week_metrics(week52())
    assert (m["resolved"], m["answered"], m["idk"]) == (45, 18, 27)
    assert m["coverage"] == pytest.approx(0.40)
    assert m["accuracy"] == pytest.approx(10 / 18)
    assert m["mean_confidence"] == pytest.approx(0.6815, abs=1e-3)
    assert m["ece"] == pytest.approx(0.1782, abs=1e-3)
    ok = rl.acceptance(m)
    assert ok == {"gap": False, "ece": False, "coverage": True, "unsourced_90": True}


def test_weekly_report_is_three_lines():
    st = rl.AlphaState()
    st.close_week("2026-W52", week52())
    rep = rl.weekly_report("2026-W52", week52(), st, "درس")
    lines = rep.splitlines()
    assert len(lines) == 3
    assert "التغطية 40.0% ✅" in lines[0]
    assert "فجوة 12.6 نقطة ❌" in lines[1] and "ECE 0.178 ❌" in lines[1] and "بلا مصدر 0 ✅" in lines[1]
    assert "α اليومي 0.672 ثابت" in lines[2] and "ما بيتطبق بدون موافقتك" in lines[2]


def test_alpha_rule_and_daily_alpha_fixed(tmp_path):
    L = rl.ResolutionLearner(tmp_path)
    for r in week52():
        L.on_resolution(r)
    assert L.state().daily() == 0.672                       # unchanged while the week runs
    prop, _ = L.close_week("2026-W52")
    a_week = prop["alpha_week"]
    assert prop["alpha_new"] == pytest.approx(0.7 * 0.672 + 0.3 * a_week, abs=1e-4)
    assert L.state().daily() == 0.672                       # closing the week only PROPOSES
    with pytest.raises(PermissionError):
        L.state().approve(approved_by="othman")
    st = L.state()
    assert st.approve(approved_by="Allan") == prop["alpha_new"]


def test_alpha_week_needs_evidence():
    few = week52()[:3]
    a, basis = rl.alpha_week(few, 0.672, 0.672)
    assert a == 0.672 and "α_week = α_old" in basis


def test_log_is_idempotent_and_one_lesson_each(tmp_path):
    L = rl.ResolutionLearner(tmp_path)
    r = rl.Resolution(qid="m1", question="BTC > 100k?", answer="yes", confidence=0.93, outcome=False,
                      resolved_at="2026-12-27")
    lesson = L.on_resolution(r)
    assert lesson.kind == "high_conf_wrong_unsourced" and lesson.status == "proposed"
    assert lesson.metric and lesson.target == "صفر"
    assert L.on_resolution(r) is None                        # second time: already logged
    assert len(L.log.all()) == 1 and len(L.proposals.all()) == 1
    rows = [json.loads(x) for x in (tmp_path / "resolutions.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows[0]["question"] == "BTC > 100k?" and rows[0]["confidence"] == 0.93 and rows[0]["outcome"] is False


@pytest.mark.parametrize("answer,conf,outcome,src,kind", [
    ("idk", 0.5, True, False, "idk_resolved"),
    ("yes", 0.85, False, False, "overconfident_wrong"),
    ("yes", 0.95, False, True, "overconfident_wrong"),          # had a source: not the «unsourced» lesson
    ("no", 0.65, True, False, "wrong"),
    ("yes", 0.55, True, False, "underconfident_right"),
    ("yes", 0.7, True, False, "right"),
])
def test_every_lesson_is_measurable(answer, conf, outcome, src, kind):
    les = rl.extract_lesson(rl.Resolution("x", "q", answer, conf, outcome, "2026-12-27", has_source=src))
    assert les.kind == kind and les.metric and les.target and les.window


def test_nothing_applies_lessons():
    assert not hasattr(rl.LessonProposals, "apply")
    assert not hasattr(rl.ResolutionLearner, "apply")
