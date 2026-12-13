"""Fix 4 (12 Dec 2026 test): the 0.95 confidence cap holds everywhere (answers had shown 0.99 and 0.98)."""
from calibrated_assistant import calibration
from calibrated_assistant.calibration import HARD_CAP, cap_text, clamp_conf
from calibrated_assistant.config import load_config
from calibrated_assistant.graph import to_probability
from calibrated_assistant.metacog import metacognize
from calibrated_assistant.models import Answer, StubModel, parse_answer
from calibrated_assistant.percept import perceive

TABLE_12DEC = """**الإجابات**

| البند | الجواب | نسبة الثقة | المصدر |
|------|--------|------------|--------|
| 1 | نعم | 0.99 | معرفة عامة في الفيزياء |
| 2 | لا | 0.99 | جغرافيا أستراليا |
| 3 | ما بعرف | 0.30 | لا يوجد مصدر موثوق |
| 4 | نعم | 0.98 | arXiv 1706.04599 |"""


def test_band_is_055_095():
    assert HARD_CAP == 0.95 and calibration.FLOOR == 0.05
    assert clamp_conf(0.99) == 0.95 and clamp_conf(1.0) == 0.95 and clamp_conf(0.01) == 0.05
    assert clamp_conf(0.72) == 0.72 and clamp_conf("x") == 0.5 and clamp_conf(float("nan")) == 0.5


def test_parse_answer_caps_model_output():
    assert parse_answer('{"answer": "yes", "confidence": 0.99, "rationale": "r"}')[1] == 0.95
    assert parse_answer('{"answer": "no", "confidence": 1.0}')[1] == 0.95
    assert parse_answer('{"answer": "yes", "confidence": 0.8}')[1] == 0.8


def test_tool_verified_answer_is_capped():
    p = perceive("2 + 2 = 4")
    d = metacognize(p, Answer("yes", 1.0, rationale="computed"), source="tool", model=StubModel(), memory=None,
                    tool_cap=0.99)                                   # even a looser tool cap passed by a caller
    assert d.answer == "yes" and d.confidence == 0.95
    assert any("hard cap" in t or "capped" in t for t in d.trace)


def test_data_source_and_risky_paths_never_exceed_cap():
    p = perceive("Bitcoin will always be above 1 dollar")
    d = metacognize(p, Answer("yes", 0.999), source="data", model=StubModel(), memory=None,
                    cited_cap=0.99, risky_cap=0.99)
    assert d.confidence <= 0.95


def test_probability_sent_out_is_inside_band():
    assert to_probability("yes", 0.99) == 0.95
    assert to_probability("no", 0.99) == 0.05
    assert to_probability("yes", 0.99, 0.02, 0.98) == 0.95          # an old, looser clamp cannot loosen it
    assert to_probability("idk", 0.9) == 0.5


def test_config_cannot_raise_the_cap():
    cfg = load_config(env={"CALIBRATED_ASSISTANT_CLAMP_HI": "0.99", "CALIBRATED_ASSISTANT_TOOL_VERIFIED_CAP": "0.98",
                           "CALIBRATED_ASSISTANT_CLAMP_LO": "0.01"})
    assert cfg.clamp_hi == 0.95 and cfg.tool_verified_cap == 0.95 and cfg.clamp_lo == 0.05
    d = load_config(env={})
    assert d.clamp_hi == 0.95 and d.tool_verified_cap == 0.95 and d.risky_cap == 0.95 and d.idk_threshold == 0.55


def test_cap_text_fixes_the_12dec_table_only_in_the_confidence_column():
    out = cap_text(TABLE_12DEC)
    assert "0.99" not in out and "0.98" not in out
    assert out.count("| 0.95 |") == 3 and "| 0.30 |" in out
    assert "arXiv 1706.04599" in out and "| 1 | نعم |" in out             # other cells untouched


def test_cap_text_inline_forms():
    assert cap_text("الجواب نعم، ثقة 0.99") == "الجواب نعم، ثقة 0.95"
    assert cap_text("confidence: 98%") == "confidence: 95%"
    assert cap_text("نسبة الثقة: **99٪**") == "نسبة الثقة: **95٪**"
    assert cap_text("ثقة 0.94 بس") == "ثقة 0.94 بس"
    assert cap_text("سرعة الضوء 299,792 كم/ث و0.999 تكرار = 1") == "سرعة الضوء 299,792 كم/ث و0.999 تكرار = 1"


def test_chat_reply_text_is_capped():
    from calibrated_assistant.telegram_bot import Assistant

    class M:
        is_stub = False

        def converse(self, system, history):
            return "| بند | ثقة |\n|---|---|\n| أ | 0.99 |"
    a = Assistant(load_config(env={}), M(), None, mcp_factory=lambda: None)
    out = a.chat([{"role": "user", "content": "x"}], "ar")
    assert "| أ | 0.95 |" in out and "0.99" not in out
