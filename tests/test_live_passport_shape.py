"""30/12/2026: «شو آخر أرقامي على ميزان اليوم؟» crashed on Othman 1.3. The public passport nests accuracy and
coverage in dicts and has nulls for a version with no record; format_public_passport_block called float(dict)."""
import json

from calibrated_assistant import answer_rules as ar
from calibrated_assistant import web_eyes as we

PASSPORT = {
    "agent_id": "calibrated-assistant", "current_version": "1.3",
    "current": {"agent_version": "1.3", "status": "no record yet", "overall": {
        "status": "no record yet", "submitted": 10, "resolved": 0, "answered_resolved": 0, "idk_resolved": 0,
        "accuracy": {"value": None, "n": 0, "ci95": None, "window": None}, "brier": None,
        "expected_calibration_error": None, "coverage": None, "mean_confidence": None}},
    "history": [{"agent_version": "1.2", "overall": {
        "submitted": 65, "resolved": 65, "answered_resolved": 24, "idk_resolved": 41,
        "accuracy": {"value": 0.5833, "n": 24, "window": {"from": "2026-12-17", "to": "2026-12-29"}},
        "brier": 0.2188, "expected_calibration_error": 0.1489,
        "coverage": {"value": 0.3692, "answered": 24, "resolved": 65}, "mean_confidence": 0.6847}}],
}


def fetcher(url, method="GET", timeout=10.0, **kw):
    return 200, "application/json", json.dumps(PASSPORT).encode()


def test_real_passport_shape_does_not_crash_and_shows_last_full_record():
    info = we.fetch_public_passport(fetcher=fetcher)
    assert info["accuracy"] is None and info["coverage"] is None and info["resolved"] == 0
    block = we.format_public_passport_block(info)
    assert "النسخة 1.3" in block and "مسجّل: 10" in block
    assert "وآخر سجل كامل: النسخة 1.2" in block and "الدقة: 58.3%" in block and "التغطية: 36.9%" in block
    assert "آخر حسم: 2026-12-29" in block


def test_metric_label_ma_baaref_is_not_a_no_info_reply():
    ctx = "[ملف ذاكرة: memory/projects/qants-mizan.md | آخر تحديث: 27/12/2026]\n## تقرير\n- انحسم: 45\n"
    good = "حسب الملف بتاريخ 27/12/2026: انحسم 45، ما بعرف 27، والتغطية 40%.\n\n⚖️ ثقة 67٪"
    out, conf = ar.fix_false_no_info("شو آخر أرقامي على ميزان؟", good, ctx)
    assert out == good and conf is None
    out2, _ = ar.fix_false_no_info("شو آخر أرقامي على ميزان؟", "ما بعرف أرقامك.", ctx)
    assert "انحسم 45" in out2


def test_past_decision_date_and_vague_cost_are_flagged():
    from calibrated_assistant import strategy as s
    raw = {"strategies": [
        {"name_ar": "أ", "cost_ar": "5 ساعات بالأسبوع", "risk": "low", "criterion_ar": "تغطية ≥ 65%", "decide_by": "2024-02-15"},
        {"name_ar": "ب", "cost_ar": "غير محددة (تقدير نوعي بلا رقم موثّق)", "risk": "medium", "criterion_ar": "فجوة ≤ 5",
         "decide_by": "2099-02-28"},
        {"name_ar": "ج", "cost_ar": "أسبوعين شغل", "risk": "high", "criterion_ar": "فجوة ≤ 4", "decide_by": "2099-03-15"}],
        "recommendation": {"pick": 2, "reason_ar": "أعلى أثر"}}
    plan = s.normalize(raw, "x", [])
    gaps = s.strategy_gaps(plan)
    assert "strategy 1: decision date 2024-02-15 is in the past" in gaps and "strategy 2: no concrete cost" in gaps
    txt = s.format_plan({"plan": plan, "version": 1, "id": "p"})
    assert "⚠️ 2024-02-15 موعد فات" in txt and "⚠️ ناقص كلفة محددة" in txt
