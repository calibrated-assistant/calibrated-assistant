"""Strategy: break the problem down from zero first (Allan's rule 27/12/2026)."""
from calibrated_assistant import strategy as s

SOURCES = [{"n": 1, "title": "Mizan passport", "book_id": "b1"}]


def test_prompt_asks_to_decompose_first():
    assert "break the problem down from zero" in s._DRAFT and "decomposition" in s._DRAFT


def test_fact_without_source_becomes_assumption_and_is_shown():
    raw = {"title_ar": "خطة", "decomposition": [
        {"part_ar": "الدقة 55.6%", "status": "fact", "basis": [1]},
        {"part_ar": "الطقس بيرفع التغطية", "status": "fact", "basis": []},
        {"part_ar": "سبب الثقة الزايدة", "status": "weird"}]}
    plan = s.normalize(raw, "رفع التغطية", SOURCES)
    st = [d["status"] for d in plan["decomposition"]]
    assert st == ["fact", "assumption", "unknown"]
    text = s.format_plan({"plan": plan, "version": 1, "id": "p1"})
    assert "التفكيك من الصفر:" in text and "الدقة 55.6% (حقيقة، مصدر 1)" in text
    assert "الطقس بيرفع التغطية (افتراض)" in text
