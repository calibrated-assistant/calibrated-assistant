"""Allan's rule 27/12/2026: each daily report updates the memory file with its date, and numbers carry their date."""
from datetime import date, datetime, timezone

from calibrated_assistant import daily_memory as dm
from calibrated_assistant import persistent_memory as pm

DEC27 = {"version": "1.2", "resolved": 45, "answered": 18, "idk": 27, "accuracy": 0.556, "confidence": 0.681,
         "coverage": 0.40, "brier": 0.2221, "ece": 0.1782, "high_conf_wrong": 0}
OLD = """# مشروع QANTS وميزان — الحالة الحالية

آخر تحديث: 26/12/2026 حوالي 17:20 بتوقيت القدس.

## ينتظر قرار Allan
- PR #22
"""
NOW = datetime(2026, 12, 27, 19, 0, tzinfo=timezone.utc)      # 21:00 in Jerusalem


def test_report_is_written_with_its_date_and_read_back(tmp_path):
    mem = tmp_path / "memory"
    (mem / "projects").mkdir(parents=True)
    (mem / "projects" / "qants-mizan.md").write_text(OLD, encoding="utf-8")
    path = dm.write_daily_report(date(2026, 12, 27), DEC27, memory_dir=mem, now=NOW,
                                 notes=["أسئلة 25/12 الخمسة فات موعد حسمها ولسا ما انحسمت"])
    text = path.read_text(encoding="utf-8")
    assert pm.extract_last_updated(text).startswith("27/12/2026")
    assert "## تقرير عثمان اليومي — 27/12/2026" in text
    for s in ("انحسم: 45", "جاوب: 18", "«ما بعرف»: 27", "55.6%", "68.1%", "40.0%", "0.2221", "0.1782",
              "غلط بثقة عالية (≥ 80%): 0", "أسئلة 25/12 الخمسة"):
        assert s in text, s
    assert "## ينتظر قرار Allan" in text and "PR #22" in text     # the rest of the file is kept


def test_next_day_report_replaces_section_and_keeps_old_as_dated_line():
    t1 = dm.apply_daily_report(OLD, date(2026, 12, 27), DEC27, now=NOW)
    t2 = dm.apply_daily_report(t1, date(2026, 12, 28), {**DEC27, "resolved": 50, "idk": 32, "coverage": 0.36},
                               now=NOW.replace(day=28))
    assert t2.count("## تقرير عثمان اليومي") == 1
    assert "## تقرير عثمان اليومي — 28/12/2026" in t2
    assert "## أرقام أقدم" in t2 and "- 27/12/2026: " in t2 and "انحسم 45" in t2
    assert pm.extract_last_updated(t2).startswith("28/12/2026")


def test_same_day_rerun_does_not_duplicate():
    t1 = dm.apply_daily_report(OLD, date(2026, 12, 27), DEC27, now=NOW)
    t2 = dm.apply_daily_report(t1, date(2026, 12, 27), DEC27, now=NOW)
    assert t2.count("## تقرير عثمان اليومي") == 1 and "أرقام أقدم" not in t2


def test_secret_in_report_is_refused():
    import pytest
    with pytest.raises(dm.DailyMemoryError):
        dm.apply_daily_report(OLD, date(2026, 12, 27), DEC27, notes=["gsk_" + "a" * 40], now=NOW)


def _ctx(day: str) -> str:
    return f"[ملف ذاكرة: memory/projects/qants-mizan.md | آخر تحديث: {day} حوالي 17:20]\nالدقة: 55.6%"


def test_yesterdays_numbers_are_not_called_today():
    ans = "أرقام اليوم: الدقة 55.6%، التغطية 40%."
    out = dm.enforce_source_date(ans, _ctx("26/12/2026"), now=NOW)
    assert "أرقام اليوم" not in out
    assert "أرقام 26/12/2026" in out
    assert "مش اليوم" not in out or "26/12/2026" in out


def test_undated_figures_get_their_source_date():
    out = dm.enforce_source_date("الدقة 55.6% والتغطية 40%.", _ctx("27/12/2026"), now=NOW)
    assert "📅 مصدر الأرقام: memory/projects/qants-mizan.md بتاريخ 27/12/2026 (اليوم)." in out


def test_dated_answer_and_non_numeric_answer_unchanged():
    dated = "حسب تقرير 27/12/2026: الدقة 55.6%."
    assert dm.enforce_source_date(dated, _ctx("27/12/2026"), now=NOW) == dated
    plain = "أهلين علان، كيفك؟"
    assert dm.enforce_source_date(plain, _ctx("26/12/2026"), now=NOW) == plain


def test_metrics_from_passport():
    data = {"current": {"agent_version": "1.2", "overall": {
        "submitted": 60, "resolved": 50, "answered_resolved": 18, "idk_resolved": 32,
        "accuracy": {"value": 0.5556}, "coverage": {"value": 0.36}, "mean_confidence": 0.6814,
        "brier": 0.2221, "expected_calibration_error": 0.1782, "overconfident_wrong": 0}}}
    m = dm.metrics_from_passport(data)
    assert m == {"version": "1.2", "sent": 60, "resolved": 50, "answered": 18, "idk": 32, "accuracy": 0.5556,
                 "confidence": 0.6814, "coverage": 0.36, "brier": 0.2221, "ece": 0.1782, "high_conf_wrong": 0}


def test_rule_five_is_in_the_memory_prompt():
    assert "ممنوع تسمّي أرقام أمس" in pm.MEMORY_RULES_PROMPT


class _BookLlm:
    is_stub = False
    name = "book-llm"

    def __init__(self, payload):
        self.payload = payload

    def complete_json(self, system, user, **kw):
        import json
        return json.dumps(self.payload)


def test_library_answer_path_applies_the_date_rule(tmp_path):
    """Integration: the grounded (library) answer path runs the guard when memory is injected."""
    from calibrated_assistant.books import Library, grounded_answer
    L = Library(tmp_path / "books")
    f = tmp_path / "mizan.txt"
    f.write_text("Othman Mizan accuracy coverage report: accuracy 55.6% coverage 40%.")
    L.add(f, "mizan.txt", title="Mizan report")
    hits = L.search("Othman Mizan accuracy coverage")
    model = _BookLlm({"answer": "أرقام اليوم: الدقة 55.6% والتغطية 40%.", "confidence": 0.8, "enough": True,
                      "citations": [{"book_id": hits[0].book_id, "locator": hits[0].locator}]})
    r = grounded_answer(model, "Othman Mizan accuracy coverage?", hits, lang="ar",
                        memory_context=_ctx("26/12/2026"))
    assert not r.idk
    assert "أرقام اليوم" not in r.answer and "26/12/2026" in r.answer


def test_older_date_in_reply_gets_a_newer_figures_note():
    out = dm.enforce_source_date("حسب الذاكرة بتاريخ 26/12/2026: التغطية 45%.\n(ثقة 69٪)", _ctx("27/12/2026"), now=NOW)
    assert "⚠️ ملف الذاكرة فيه أرقام أحدث بتاريخ 27/12/2026" in out and out.endswith("(ثقة 69٪)")
