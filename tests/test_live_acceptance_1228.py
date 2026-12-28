"""Live acceptance tests of 28/12/2026 (after PR #48 + PR #13): the three failures and their fixes."""
import shutil
from datetime import datetime, timezone
from pathlib import Path

from calibrated_assistant import calibration
from calibrated_assistant import daily_memory as dm
from calibrated_assistant import persistent_memory as pm
from calibrated_assistant import strategy as s
from calibrated_assistant import textclean

FIX = Path(__file__).parent / "fixtures" / "memory_1228"
NOW = datetime(2026, 12, 27, 22, 39, tzinfo=timezone.utc)      # 28/12/2026 00:39 Jerusalem


def mem(tmp_path):
    dst = tmp_path / "memory"
    shutil.copytree(FIX, dst)
    return dst


# ---------------------------------------------------------------- test 1: «شو مستني موافقتي؟»

def test_every_pending_item_keeps_its_source_and_reason_after_dedupe(tmp_path):
    ctx = pm.build_memory_context("شو مستني موافقتي؟", memory_dir=mem(tmp_path))
    reply, conf = pm.format_pending_answer(ctx)
    out = textclean.dedupe_lines(reply)            # the bot dedupes every reply before sending
    items = [ln for ln in out.split("\n") if ln.startswith("- ")]
    assert len(items) == 7
    for n in range(1, 8):
        assert f"[بند {n}] المصدر: memory/projects/" in out
    lines = out.split("\n")
    for needle in ("قرار تفعيل أو إبقاء التعلم الذاتي", "أداة التعلم من الحسم وقاعدة تاريخ الأرقام"):
        i = next(k for k, ln in enumerate(lines) if ln.startswith("- ") and needle in ln)
        assert "المصدر:" in lines[i + 1] and "السبب:" in lines[i + 1]
    assert conf <= 0.95


def test_pending_decision_options_cover_every_item_with_reason_and_source(tmp_path):
    ctx = pm.build_memory_context("شو مستني موافقتي؟", memory_dir=mem(tmp_path))
    out = textclean.dedupe_lines(pm.format_pending_answer(ctx)[0])
    for n in range(1, 8):
        line = next(ln for ln in out.split("\n") if ln.startswith(f"◉ بدي أقرر بالبند {n} "))
        assert "| السبب:" in line and "| المصدر: memory/projects/" in line
    assert "للبنود من 4" not in out


# ---------------------------------------------------------------- test 2: «شو آخر أرقامي على ميزان اليوم؟»

CTX = "[ملف ذاكرة: memory/projects/qants-mizan.md | آخر تحديث: 27/12/2026 حوالي 23:20 بتوقيت القدس]\nالتغطية: 36%"


def test_date_guard_does_not_break_daily_word_or_today_date():
    ans = ("أحدث أرقام ميزان موجودة بتقرير عثمان اليومي 27/12/2026 وفحصه الحي الساعة 23:16: انبعت 60، انحسم 50، "
           "تغطية 36%. لم يُفحص مصدر حي اليوم (28/12/2026)، فالأرقام من 27/12/2026.")
    out = dm.enforce_source_date(ans, CTX, now=NOW)
    assert "حسب 27/12/2026: ي" not in out
    assert "حسب 27/12/2026: (28/12/2026)" not in out
    assert "تقرير عثمان اليومي 27/12/2026" in out
    assert "لم يُفحص مصدر حي اليوم (28/12/2026)" in out


def test_date_guard_still_replaces_today_numbers():
    out = dm.enforce_source_date("الأرقام اليوم: التغطية 36%", CTX, now=NOW)
    assert "اليوم" not in out and "27/12/2026" in out
    out = dm.enforce_source_date("أرقام اليوم: الدقة 55.6%", CTX, now=NOW)
    assert "أرقام اليوم" not in out and "أرقام 27/12/2026" in out


def test_conflict_line_uses_latest_live_check_figures():
    body = (FIX / "projects" / "qants-mizan.md").read_text(encoding="utf-8")
    latest = pm.extract_named_metrics(pm.latest_figures_text(body))
    assert latest["resolved"] == "50" and latest["coverage"] == "36%" and latest["sent"] == "60"
    ctx = ("[ملف ذاكرة: memory/projects/qants-mizan.md | آخر تحديث: 27/12/2026 حوالي 23:20 بتوقيت القدس]\n" + body)

    class Hit:
        title = "Lesson: تعديل من Allan: معايرة الثقة والتحقق من المصادر (25/12/2026)"
        text = "ميزان: انبعت 50، انحسم 39 (18 جاوب، 21 «ما بعرف»)، التغطية 46.2%."
        locator = "§1"
        book_id = "lesson"

    conflicts = pm.detect_memory_conflicts(ctx, [Hit()])
    assert conflicts
    line = pm.conflict_comparison_line(conflicts)
    mem_side = line.split("مقابل المكتبة")[0]
    assert "انحسم 50" in mem_side and "التغطية 36%" in mem_side
    assert "انحسم 45" not in mem_side and "40%" not in mem_side


def test_latest_figures_without_live_check_section_unchanged():
    body = "## تقرير\n- انحسم: 40\n- التغطية: 45%\n"
    assert pm.latest_figures_text(body) == body


# ---------------------------------------------------------------- test 3: strategy

RAW = {
    "title_ar": "خطة رفع تغطية ودقة عثمان على ميزان",
    "assumptions": [
        {"text_ar": "البيانات المتاحة للطقس متوفرة في الوقت الحقيقي", "confidence": 0.85},
        {"text_ar": "المكتبة الجديدة ستتم دمجها بدون مشاكل تقنية", "confidence": 0.75},
        {"text_ar": "المستخدمين سيستجيبوا لتغييرات في نظام النقاط", "confidence": 0.70},
    ],
    "strategies": [
        {"name_ar": "تحسين التحقق من المصادر", "cost_ar": "$200", "risk": "medium",
         "criterion_ar": "تغطية ≥70% بعد 60 يوم", "decide_by": "2027-02-27"},
        {"name_ar": "تعديل نموذج الثقة", "cost_ar": "$100", "risk": "low",
         "criterion_ar": "متوسط الثقة ≈ الدقة بعد 45 يوم", "decide_by": "2027-02-10"},
        {"name_ar": "تحسين نظام النقاط", "cost_ar": "150 دولار", "risk": "medium",
         "criterion_ar": "نقاط إجمالية ≥80% بعد 30 يوم", "decide_by": "2027-01-31"},
    ],
    "recommendation": {"pick": 2, "reason_ar": "تكلفة منخفضة"},
    "confidence": 0.6,
}


def test_strategy_drops_unsourced_money_and_assumption_percentages():
    plan = s.normalize(RAW, "رفع التغطية", [])
    txt = s.format_plan({"plan": plan, "version": 1, "id": "pl_test"})
    for bad in ("$200", "$100", "150 دولار", "(85%)", "(75%)", "(70%)"):
        assert bad not in txt
    assert txt.count("الكلفة: غير محددة (تقدير نوعي بلا رقم موثّق)") == 3
    assert txt.count("(تقدير نوعي بلا رقم موثّق)") >= 6
    assert "الاستراتيجيات (3 من 3):" in txt
    assert txt.count("معيار الحكم:") == 3 and txt.count("موعد الحكم:") == 3 and txt.count("المخاطرة:") == 3
    assert "ترشيحي: 2)" in txt
    assert "تغطية ≥70% بعد 60 يوم" in txt            # numeric decision criteria stay


def test_strategy_keeps_qualitative_and_sourced_costs():
    assert s.honest_cost("تعديل كود صغير") == "تعديل كود صغير"
    assert s.honest_cost("") == "مش محددة"
    assert s.honest_cost("$20 حسب تقرير 26/12/2026") == "$20 حسب تقرير 26/12/2026"


def test_invariants_unchanged():
    import calibrated_assistant
    assert calibrated_assistant.__version__ == "1.3"
    assert calibration.MIZAN_ALPHA == 0.672
    assert calibration.UNRESOLVED_CONFLICT_CAP == 0.70
