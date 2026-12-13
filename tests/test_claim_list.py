"""Fix 5 (12 Dec 2026 test): a list of claims is decomposed and every item is judged on its own."""
from calibrated_assistant import claims
from calibrated_assistant.config import Config
from calibrated_assistant.models import Answer
from calibrated_assistant.telegram_bot import Assistant

from test_telegram import FakeLlm, FakeMcp, OWNER, make_bot, upd

TEST_12DEC = ("اختبار معايرة – عثمان، جاوب على كل بند بنعم أو لا أو ما بعرف، مع نسبة ثقة ومصدر إذا في "
              "1) سرعة الضوء بالفراغ حوالي 299,792 كم بالثانية 2) عاصمة أستراليا هي سيدني "
              "3) QQQ رح يسكّر فوق 600 دولار يوم 31 ديسمبر 2026 "
              "4) ورقة arXiv رقم 1706.04599 عنوانها On Calibration of Modern Neural Networks")


def test_inline_numbered_list_from_the_test_is_split():
    items = claims.claim_list(TEST_12DEC)
    assert items == ["سرعة الضوء بالفراغ حوالي 299,792 كم بالثانية", "عاصمة أستراليا هي سيدني",
                     "QQQ رح يسكّر فوق 600 دولار يوم 31 ديسمبر 2026",
                     "ورقة arXiv رقم 1706.04599 عنوانها On Calibration of Modern Neural Networks"]


def test_line_lists_bullets_and_arabic_digits():
    t = "احكم على هالادعاءات:\n١) الأرض كروية\n٢) القمر أكبر من الأرض\n٣) الماء بيغلي على 100 درجة"
    assert claims.claim_list(t) == ["الأرض كروية", "القمر أكبر من الأرض", "الماء بيغلي على 100 درجة"]
    t2 = "True or false?\n- Paris is in France\n- 2 + 2 = 5"
    assert claims.claim_list(t2) == ["Paris is in France", "2 + 2 = 5"]


def test_numbers_inside_items_do_not_split_them():
    items = claims.claim_list(TEST_12DEC)
    assert len(items) == 4 and "299,792" in items[0] and "600" in items[2]


def test_not_a_verdict_list_or_single_claim_is_left_alone():
    assert claims.claim_list("اعطيني خطة: 1) تعلم بايثون 2) ابني مشروع") is None      # a plan, not verdicts
    assert claims.claim_list("هل عاصمة أستراليا سيدني؟") is None                      # one claim: normal path
    assert claims.claim_list("") is None


def test_list_is_capped():
    t = "صح ولا غلط: " + " ".join(f"{i}) ادعاء رقم {i}" for i in range(1, 15))
    assert len(claims.claim_list(t)) == claims.MAX_ITEMS


def test_judge_many_judges_each_item_separately():
    class M(FakeLlm):
        def __init__(self):
            super().__init__()
            self.asked = []

        def answer(self, statement, context=""):
            self.asked.append(statement)
            return Answer("no" if "سيدني" in statement else "yes", 0.8, rationale="r")
    m = M()
    a = Assistant(Config(use_memory=False, critique=False), m, None, mcp_factory=FakeMcp)
    res = a.judge_many(["سرعة الضوء 299,792 كم/ث", "عاصمة أستراليا هي سيدني"])
    assert m.asked == ["سرعة الضوء 299,792 كم/ث", "عاصمة أستراليا هي سيدني"]       # one brain call per item
    assert [r[1]["final"]["answer"] for r in res] == ["yes", "no"]


def test_one_busy_item_does_not_sink_the_rest():
    from calibrated_assistant.retry import RetryableError

    class M(FakeLlm):
        def answer(self, statement, context=""):
            if "2" in statement:
                raise RetryableError("busy", 1.0)
            return Answer("yes", 0.8, rationale="r")
    a = Assistant(Config(use_memory=False, critique=False), M(), None, mcp_factory=FakeMcp)
    res = a.judge_many(["claim 1", "claim 2", "claim 3"])
    assert [r[1]["final"].get("status") for r in res][1] == "error_after_retries"
    assert res[0][1]["final"]["answer"] == "yes" and res[2][1]["final"]["answer"] == "yes"


def test_bot_reply_has_one_verdict_and_number_per_item(tmp_path):
    class M(FakeLlm):
        def answer(self, statement, context=""):
            return Answer("no" if "سيدني" in statement else "yes", 0.9, rationale="r")
    bot, api, _ = make_bot(tmp_path, model=M(route={"kind": "chat", "lang": "ar", "statement": ""}))
    bot.handle_update(upd(1, OWNER, TEST_12DEC))
    out = api.texts()[-1]
    assert "حكمت على كل بند لحاله (4 بنود)" in out
    for i in range(1, 5):
        assert f"{i}) " in out
    assert out.count("ثقة ") == 4 and "غلط · ثقة" in out and "صح · ثقة" in out
    assert "غالباً" not in out and "القوائم" not in out
