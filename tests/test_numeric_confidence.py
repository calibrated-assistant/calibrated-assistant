"""Fix 3 (12 Dec 2026 test): every answer shows its confidence as a NUMBER (e.g. 72%), never words like «غالباً»."""
import re

from calibrated_assistant import friend
from calibrated_assistant.config import load_config
from calibrated_assistant.telegram_bot import Assistant

WORDS = ("غالباً", "متأكد تقريباً", "مش متأكد", "Probably")


class Chat:
    is_stub = False

    def __init__(self, reply):
        self.reply, self.systems = reply, []

    def converse(self, system, history):
        self.systems.append(system)
        return self.reply


def _assistant(reply):
    m = Chat(reply)
    return Assistant(load_config(env={}), m, None, mcp_factory=lambda: None), m


def test_chat_answer_ends_with_the_number_from_the_marker():
    a, m = _assistant("الـ ReAct بيدمج التفكير مع الأدوات.\n[[ثقة: 72]]")
    out = a.chat([{"role": "user", "content": "شو هو ReAct؟"}], "ar")
    # Mizan calibrator α = 0.672: 0.5 + 0.672 * (0.72 - 0.5) = 0.6478 -> 65%
    assert out.endswith("⚖️ ثقة 65٪") and "[[" not in out and a.last_confidence == 0.65
    assert "[[ثقة:" in m.systems[0]                                   # the model is asked for the number
    raw_out = a.chat([{"role": "user", "content": "شو هو ReAct؟"}], "ar", calibrate_alpha=None)
    assert raw_out.endswith("⚖️ ثقة 72٪") and a.last_confidence == 0.72


def test_chat_answer_without_marker_still_shows_a_number():
    a, _ = _assistant("جواب بدون رقم")
    out = a.chat([{"role": "user", "content": "x"}], "ar")
    assert out.endswith("⚖️ ثقة 50٪") and a.last_confidence == 0.5   # p=0.5: honest "no estimate", still a number


def test_marker_variants_and_band():
    assert friend.split_confidence("a\n[[confidence: 0.8]]") == ("a", 0.8)
    assert friend.split_confidence("a [[ثقة: 85٪]]") == ("a", 0.85)
    assert friend.with_confidence("a\n[[ثقة: 99]]", "ar")[0].endswith("ثقة 95٪")    # display never above the cap
    assert friend.with_confidence("a\n[[ثقة: 1]]", "en")[0].endswith("Confidence 5%")


def test_claim_reply_head_is_a_number_never_a_word():
    for ans, conf, want in (("yes", 0.9, "صح · ثقة 90٪"), ("no", 0.8, "غلط · ثقة 80٪"), ("idk", 0.5, "ما بعرف · ثقة 50٪")):
        out = friend.friendly_claim(None, "x", {"final": {"answer": ans, "confidence": conf},
                                               "first": {"answer": ans, "rationale": "سبب"}}, "ar")
        assert out.splitlines()[0] == want and not any(w in out for w in WORDS)
    en = friend.friendly_claim(None, "x", {"final": {"answer": "yes", "confidence": 0.8}, "first": {}}, "en")
    assert en.startswith("Yes · 80% confidence")


def test_model_cannot_rewrite_the_verdict_line():
    class M:
        def converse(self, system, history):
            return "غالباً صح لأنه هيك"                                  # even if the model slips a word in
    out = friend.friendly_claim(M(), "x", {"final": {"answer": "yes", "confidence": 0.8},
                                          "first": {"answer": "yes", "rationale": "r"}}, "ar")
    assert out.splitlines()[0] == "صح · ثقة 80٪"


def test_book_answer_tail_is_a_number():
    class R:
        idk, answer, confidence, citations = False, "MemGPT بيرحّل الذاكرة.", 0.86, []
    out = friend.friendly_book_answer(R(), {}, "ar")
    assert "(ثقة 86٪)" in out and not any(w in out for w in WORDS)


def test_small_talk_gets_no_confidence_line():
    assert friend.strip_conf_line("أهلين! كيفك؟\n\n⚖️ ثقة 50٪") == "أهلين! كيفك؟"


def test_prompt_no_longer_teaches_vague_words():
    assert "«غالباً…»" not in friend.SIMPLE_SYSTEM
    assert re.search(r"never use vague confidence words", friend.SIMPLE_SYSTEM)
