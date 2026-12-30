"""Fixes from the 30/12/2026 live acceptance run on Othman 1.3."""
import json

from calibrated_assistant import answer_rules as ar
from calibrated_assistant import strategy as s

CTX = """[ملف ذاكرة: memory/projects/qants-mizan.md | آخر تحديث: 30/12/2026 حوالي 14:00]
## قاعدة ثابتة
- اذكر التاريخ.

## تقرير عثمان اليومي — 30/12/2026
- انحسم: 65
- «ما بعرف»: 41
- التغطية: 36.9%

## فحص حي لاحق — 27/12/2026
- انبعت: 60، انحسم: 50 (جاوب 18، «ما بعرف» 32)، التغطية 36%.
"""


def test_no_info_rebuild_uses_one_snapshot_only():
    out, conf = ar.fix_false_no_info("شو آخر أرقامي على ميزان؟", "ما في معلومات.", CTX)
    assert "انحسم 65" in out and "التغطية 36.9" in out
    assert "انبعت 60" not in out and "انحسم 50" not in out       # the older section is not mixed in
    assert conf <= 0.70


def test_vague_cost_is_a_gap():
    assert not s.cost_is_concrete("غير محددة (تقدير نوعي بلا رقم موثّق)")
    assert s.cost_is_concrete("ساعتين تعديل كود وفحص")
    raw = {"strategies": [{"name_ar": f"س{i}", "cost_ar": "غير محددة", "risk": "low", "criterion_ar": "فجوة ≤ 7",
                           "decide_by": "2027-01-10"} for i in (1, 2, 3)],
           "recommendation": {"pick": 1, "reason_ar": "أرخص"}}
    plan = s.normalize(raw, "x", [])
    assert [g for g in s.strategy_gaps(plan) if "cost" in g] == [
        "strategy 1: no concrete cost", "strategy 2: no concrete cost", "strategy 3: no concrete cost"]


class Llm:
    is_stub = False
    name = "m"

    def __init__(self):
        self.users = []

    def complete_json(self, system, user, **kw):
        self.users.append(json.loads(user))
        if "pre-mortem" in system:
            return json.dumps({"confidence": 0.6})
        return json.dumps({"title_ar": "خطة", "strategies": [
            {"name_ar": f"س{i}", "cost_ar": "ساعة شغل", "risk": "low", "criterion_ar": "فجوة ≤ 7",
             "decide_by": "2027-01-10"} for i in (1, 2, 3)], "recommendation": {"pick": 1, "reason_ar": "أرخص"}})


def test_strategy_gets_the_dated_memory(tmp_path):
    llm = Llm()
    st = s.Strategist(s.StrategyStore(tmp_path / "s.sqlite3"), model=llm)
    st.build("ارفع تغطية عثمان على ميزان", memory=CTX)
    first = llm.users[0]
    assert "انحسم: 65" in first["memory"] and "newest dated figure" in first["memory_rule"]
