"""Allan's final spec (27/12/2026): live commitment rules, strategies, solution paths, gates and fixed constants."""
import json

import pytest

from calibrated_assistant import answer_rules as ar
from calibrated_assistant import calibration, policy
from calibrated_assistant import persistent_memory as pm
from calibrated_assistant import resolution_learning as rl
from calibrated_assistant import strategy as s
from calibrated_assistant.explore import Solutions, format_solutions, normalize_paths
from test_telegram import OWNER, FakeLlm, make_bot, upd

MEM = """# مشروع QANTS وميزان — الحالة الحالية

آخر تحديث: 27/12/2026 حوالي 23:20 بتوقيت القدس.

## فحص حي لاحق — 27/12/2026 الساعة 23:16 (جواز ميزان)
- انحسم: 50
- «ما بعرف»: 32
- التغطية: 36%
- الدقة: 55.6%
- متوسط الثقة: 68.1%
- غلط بثقة عالية: 0

## ينتظر قرار Allan
- PR #22 (تقوية الإرسال اليومي لميزان): مفتوح، ومستني موافقة علان على الدمج
- قرار تفعيل أو إبقاء التعلم الذاتي والرادار مطفيين
"""


def seed(tmp_path):
    mem = tmp_path / "work" / "memory"
    (mem / "projects").mkdir(parents=True)
    (mem / "owner.md").write_text("# علان\n\nآخر تحديث: 26/12/2026\n\n- المالك علان.\n", encoding="utf-8")
    (mem / "projects" / "qants-mizan.md").write_text(MEM, encoding="utf-8")
    return mem


# ---------------------------------------------------------------- constants and gates stay fixed

def test_fixed_constants():
    assert calibration.MIZAN_ALPHA == 0.672
    assert calibration.UNRESOLVED_CONFLICT_CAP == 0.70
    assert calibration.HARD_CAP == 0.95
    assert ar.MEMORY_ONLY_CAP == 0.70
    assert rl.DAILY_ALPHA == 0.672


@pytest.mark.parametrize("action", ["send", "merge", "publish", "deploy", "delete", "spend", "prices", "partnerships"])
def test_every_gate_needs_allans_click(action):
    assert action in policy.ALLAN_GATES and policy.needs_owner_click(action)
    with pytest.raises(policy.ApprovalRequired):
        policy.check_action(action, owner_clicked=True, by="othman")
    policy.check_action(action, owner_clicked=True, by="owner_telegram_click")


def test_rule_six_in_memory_prompt():
    assert "الإرسال باسمه خارج القوالب، الدمج، النشر، الحذف، الصرف، الأسعار والشراكات" in pm.MEMORY_RULES_PROMPT


# ---------------------------------------------------------------- buttons need a source and a reason

def test_buttons_without_source_and_reason_are_removed():
    txt = "بقترح نكمّل.\n◉ موافق\n◉ لا هلّق\n\n⚖️ ثقة 66٪"
    out = ar.require_sourced_options(txt)
    assert "◉" not in out and "شلت أزرار القرار" in out and out.endswith("⚖️ ثقة 66٪")


def test_buttons_with_source_and_reason_stay():
    txt = ("PR #22 مفتوح.\nالمصدر: memory/projects/qants-mizan.md (27/12/2026) · السبب: الدمج بوابة بإيدك\n"
           "◉ وافق على البند 1\n◉ أجّل الكل هلّق\n\n⚖️ ثقة 66٪")
    assert ar.require_sourced_options(txt) == txt


def test_pending_answer_has_every_item_with_source_reason_and_buttons(tmp_path):
    mem = seed(tmp_path)
    ctx = pm.build_memory_context("شو مستني موافقتي؟", memory_dir=mem)
    reply, conf = pm.format_pending_answer(ctx)
    assert "PR #22" in reply and "التعلم الذاتي والرادار" in reply
    assert reply.count("المصدر: memory/projects/qants-mizan.md (آخر تحديث: 27/12/2026") == 2
    assert "السبب: الدمج بوابة بإيدك" in reply
    assert "◉ بدي أقرر بالبند 1 | السبب:" in reply and "◉ بدي أقرر بالبند 2 | السبب:" in reply and "◉ أجّل الكل هلّق | السبب:" in reply
    assert ar.require_sourced_options(reply) == reply          # the buttons pass the source-and-reason rule
    assert conf <= 0.95


# ---------------------------------------------------------------- never «ما في معلومات» about a number in memory

def test_no_info_about_memory_numbers_is_rebuilt_from_memory(tmp_path):
    mem = seed(tmp_path)
    ctx = pm.build_memory_context("شو آخر أرقامي على ميزان اليوم؟", memory_dir=mem)
    out, conf = ar.fix_false_no_info("شو آخر أرقامي على ميزان اليوم؟", "ما في معلومات عن أرقامك.\n\n⚖️ ثقة 60٪",
                                     ctx.prompt)
    assert "ما في معلومات" not in out
    assert "27/12/2026" in out and "التغطية 36" in out and "ما بعرف 32" in out
    assert "ما فحصت مصدر حي بهالرد." in out
    assert conf <= 0.70 and "⚖️ ثقة" in out


def test_no_info_is_left_alone_when_memory_has_no_numbers():
    out, conf = ar.fix_false_no_info("شو أرقام المتجر؟", "ما في معلومات.", "[ملف ذاكرة: x.md | آخر تحديث: 27/12/2026]\nبلا أرقام")
    assert out == "ما في معلومات." and conf is None


def test_conflict_reply_capped_at_70_and_says_no_live_check():
    txt = "⚠️ تعارض: الملف (27/12) بيقول 50 والدرس (25/12) بيقول 39.\n\n⚖️ ثقة 84٪"
    out, conf = ar.cap_conflict_confidence(txt)
    assert conf == 0.70 and "⚖️ ثقة 70٪" in out and "ما فحصت مصدر حي بهالرد." in out


def test_chat_path_applies_the_rules_end_to_end(tmp_path):
    mem = seed(tmp_path)

    class NoInfoLlm(FakeLlm):
        def converse(self, system, history):
            return "ما في معلومات عن أرقامك اليوم. [[ثقة: 80]]"

    bot, api, _ = make_bot(tmp_path, model=NoInfoLlm())
    bot.memory_dir = mem
    bot.handle_update(upd(1, OWNER, "شو آخر أرقامي على ميزان اليوم؟"))
    sent = api.sent[-1]["text"] if isinstance(api.sent[-1], dict) else str(api.sent[-1])
    assert "ما في معلومات" not in sent and "27/12/2026" in sent and "36" in sent


# ---------------------------------------------------------------- strategies

RAW_PLAN = {
    "title_ar": "رفع التغطية", "decomposition": [{"part_ar": "التغطية 36%", "status": "fact", "basis": [1]}],
    "assumptions": [{"text_ar": "أسئلة الطقس قابلة للحسم من مصدر مسموح", "confidence": 0.6}],
    "strategies": [
        {"name_ar": "مصدر الطقس", "cost_ar": "تعديل كود صغير", "risk": "low", "risk_ar": "مصدر يتعطل",
         "criterion_ar": "التغطية ≥ 40% على آخر 20 سؤال", "decide_by": "2027-01-10"},
        {"name_ar": "سقف ثقة للعدّادات", "cost_ar": "ساعة شغل", "risk": "medium", "risk_ar": "تغطية أقل",
         "criterion_ar": "فجوة الثقة ≤ 7 نقاط", "decide_by": "2027-01-10"},
        {"name_ar": "ما بعرف أذكى", "cost_ar": "تجربة أسبوع", "risk": "high", "risk_ar": "أخطاء أكثر",
         "criterion_ar": "صفر غلط فوق 90% بلا مصدر", "decide_by": "2027-01-17"}],
    "recommendation": {"pick": 1, "reason_ar": "أرخص وأسرع أثر على التغطية"},
}
SRC = [{"n": 1, "title": "جواز ميزان", "book_id": "b1"}]


def test_plan_has_three_strategies_criteria_dates_and_one_pick():
    plan = s.normalize(RAW_PLAN, "رفع التغطية", SRC)
    assert s.strategy_gaps(plan) == []
    txt = s.format_plan({"plan": plan, "version": 1, "id": "p1"})
    assert "الاستراتيجيات (3 من 3):" in txt
    assert "معيار الحكم: التغطية ≥ 40% على آخر 20 سؤال · موعد الحكم: 2027-01-10" in txt
    assert "ترشيحي: 1) مصدر الطقس، لأنه أرخص وأسرع أثر على التغطية" in txt
    assert "الافتراضات:" in txt and "التفكيك من الصفر:" in txt


def test_plan_gaps_are_named_not_hidden():
    raw = dict(RAW_PLAN, strategies=RAW_PLAN["strategies"][:2] + [{"name_ar": "ثالثة", "criterion_ar": "أحسن",
                                                                    "decide_by": "قريباً"}], recommendation={})
    plan = s.normalize(raw, "x", SRC)
    gaps = s.strategy_gaps(plan)
    assert "strategy 3: no numeric criterion" in gaps and "strategy 3: no decision date" in gaps
    txt = s.format_plan({"plan": plan, "version": 1, "id": "p1"})
    assert "⚠️ ناقص معيار رقمي" in txt and "⚠️ ناقص موعد" in txt and "⚠️ ما في ترشيح بسبب واضح." in txt


class PlanLlm:
    is_stub = False
    name = "plan-llm"

    def __init__(self, first, repair):
        self.calls, self.first, self.repair = [], first, repair

    def complete_json(self, system, user, **kw):
        self.calls.append(system[:40])
        if "fixing the strategies" in system:
            return json.dumps(self.repair)
        if "pre-mortem" in system:
            return json.dumps({"confidence": 0.6})
        return json.dumps(self.first)


def test_build_repairs_missing_strategies_once(tmp_path):
    first = dict(RAW_PLAN, strategies=RAW_PLAN["strategies"][:1], recommendation=None)
    llm = PlanLlm(first, {"strategies": RAW_PLAN["strategies"], "recommendation": RAW_PLAN["recommendation"]})
    st = s.Strategist(s.StrategyStore(tmp_path / "s.sqlite3"), model=llm)
    rec = st.build("ارفع تغطية عثمان على ميزان")
    assert s.strategy_gaps(rec["plan"]) == []
    assert sum(1 for c in llm.calls if "fixing" in c) == 1


# ---------------------------------------------------------------- solution paths

def test_paths_keep_only_documented_examples_and_drop_unsourced_numbers():
    obj = {"paths": [
        {"title": "مصدر رسمي للطقس", "how": "نضيف المصدر للقائمة.", "kind": "conventional",
         "breaks": "المصدر يتعطل", "drop_when": "إذا التغطية ما طلعت بأسبوعين",
         "examples": [{"text": "سؤال طقس برلين", "source_id": "b1"}, {"text": "قصة شركة", "source_id": "made-up"}]},
        {"title": "سقف للعدّادات", "how": "بنخفف الثقة 15 نقطة. وبنراقب.", "kind": "conventional",
         "breaks": "التغطية تنزل", "drop_when": "فجوة الثقة ما نزلت"},
        {"title": "سوق داخلي بين النماذج", "how": "ثلاث نماذج بتصوّت.", "kind": "unconventional",
         "breaks": "كلفة", "drop_when": "إذا ما تحسن Brier"}]}
    res = normalize_paths(obj, "رفع التغطية", "ar", {"b1"}, {"b1": "جواز ميزان"})
    assert len(res.paths) == 3 and res.problems() == []
    assert res.paths[0].examples == [{"text": "سؤال طقس برلين", "source": "جواز ميزان"}]
    assert "15" not in res.paths[1].how and res.paths[1].removed_numbers
    txt = format_solutions(res)
    assert "[غير مألوف]" in txt and "شو بيكسره:" in txt and "متى نتركه:" in txt
    assert "ما لقيت مثال موثّق" in txt


def test_paths_problems_are_reported():
    res = normalize_paths({"paths": [{"title": "أ", "kind": "conventional"}]}, "x", "ar", set(), {})
    probs = res.problems()
    assert any("1 مسار بس" in p for p in probs) and any("غير مألوف" in p for p in probs)


# ---------------------------------------------------------------- routing in chat

def test_intents():
    assert ar.wants_strategy("بدي استراتيجية لرفع التغطية")
    assert ar.wants_paths("اقترح علي حلول لمشكلة التغطية")
    assert ar.wants_lesson("واعطيني درس تعلم ذاتي واحد من آخر حسم")
    assert not ar.wants_strategy("كيفك اليوم؟") and not ar.wants_lesson("شو أرقامي؟")


def test_lesson_from_last_resolution_in_chat(tmp_path):
    mem = seed(tmp_path)
    folder = rl.default_folder(memory_dir=mem)
    L = rl.ResolutionLearner(folder)
    L.on_resolution(rl.Resolution("mzpool-2026-12-25-01", "Berlin max temp >= 7.3?", "idk", 0.5, None,
                                  "2026-12-27"))
    bot, api, _ = make_bot(tmp_path)
    bot.memory_dir = mem
    out = bot._route_method("اعطيني درس تعلم ذاتي واحد من آخر حسم", "ar")
    assert "mzpool-2026-12-25-01" in out and "مقترح بس" in out and "القياس:" in out
    assert L.state().daily() == 0.672
