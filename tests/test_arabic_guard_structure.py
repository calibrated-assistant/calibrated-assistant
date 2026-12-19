"""The «must be Arabic» guard keeps a structured answer whole and never re-writes the confidence footer."""
from __future__ import annotations

from calibrated_assistant import friend

STRUCT_EN = ("## Mizan code (1)\n- One Cloudflare worker serves the public routes\n- storage lives in a durable object\n"
             "## Mizan code (2)\n- five questions every day\n- the void rule has three reasons\n"
             "(ثقة 75٪) · من: Lesson: ميزان")


class Translator:
    def __init__(self, out):
        self.out, self.prompts = out, []

    def converse(self, system, messages):
        self.prompts.append(messages[0]["content"])
        return self.out


def test_structured_translation_keeps_shape_and_footer():
    m = Translator("## كود ميزان (1)\n- عامل واحد\n- التخزين\n## كود ميزان (2)\n- خمس أسئلة\n- ثلاث أسباب")
    out = friend.enforce_arabic(m, STRUCT_EN)
    assert "Keep EXACTLY the same structure" in m.prompts[0] and "at most 5 lines" not in m.prompts[0]
    assert "(ثقة 75٪)" not in m.prompts[0]                     # the footer never goes to the model
    assert out.endswith("(ثقة 75٪) · من: Lesson: ميزان") and "## كود ميزان (2)" in out


def test_failed_translation_of_structured_answer_keeps_the_answer():
    out = friend.enforce_arabic(Translator("still English here, sorry"), STRUCT_EN)
    assert out == STRUCT_EN


def test_short_reply_still_gets_fallback_and_retries_once():
    m = Translator("still English")
    assert friend.enforce_arabic(m, "AI is technology that lets computers learn from data") == friend.ARABIC_FALLBACK
    assert len(m.prompts) == 2


def test_footer_split():
    body, foot = friend._split_footer("نص\n\n⚖️ ثقة 70٪")
    assert body == "نص" and foot.strip() == "⚖️ ثقة 70٪"
