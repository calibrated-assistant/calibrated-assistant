"""Fix 2 (12 Dec 2026 test): a claim about something after the model's knowledge cutoff is never a flat «no».
The answer is «ما بعرف» (or a tool check). Enforced in the prompts AND by a post-check."""
from calibrated_assistant import cutoff, friend, models
from calibrated_assistant.config import load_config
from calibrated_assistant.metacog import metacognize
from calibrated_assistant.models import Answer
from calibrated_assistant.percept import perceive

ENV = {"OTHMAN_KNOWLEDGE_CUTOFF": "2024-06"}


def meta(statement, first, model, **kw):
    kw.setdefault("source", "model")
    return metacognize(perceive(statement), first, model=model, memory=None, **kw)


def test_markers_years_and_arxiv_ids():
    assert cutoff.after_cutoff_markers("QQQ will close above 600 on 31 December 2026", ENV)
    assert cutoff.after_cutoff_markers("Why Do Multi-Agent LLM Systems Fail is arXiv 2503.13657", ENV)
    assert not cutoff.after_cutoff_markers("On Calibration of Modern Neural Networks is arXiv 1706.04599", ENV)
    assert not cutoff.after_cutoff_markers("The speed of light is about 299,792 km/s", ENV)
    assert cutoff.cutoff({"OTHMAN_KNOWLEDGE_CUTOFF": "bad"}) == (2024, 6)
    assert cutoff.cutoff({"OTHMAN_KNOWLEDGE_CUTOFF": "2025-01"}) == (2025, 1)


def test_guard_only_touches_no():
    assert cutoff.guard("ERC-8004 defines agent identity on Ethereum", "no", "There is no known ERC-8004 standard.")
    assert cutoff.guard("ERC-8004 defines agent identity", "no", "ما في معيار ERC-8004 معروف لهوية الوكلاء")
    assert not cutoff.guard("ERC-8004 defines agent identity", "yes", "no known standard")
    assert not cutoff.guard("Sydney is the capital of Australia", "no", "The capital is Canberra.")
    assert not cutoff.guard("Humans use only 10% of their brain", "no", "This is a well-known myth.")


def test_erc8004_case_becomes_idk(scripted):
    m = scripted(first=("no", 0.8), rationale="There is no known ERC-8004 standard for agent identity.")
    d = meta("ERC-8004 defines identity and reputation for agents on Ethereum", Answer("no", 0.8,
             rationale="There is no known ERC-8004 standard for agent identity."), m, critique=False)
    assert d.answer == "idk" and d.status == "honest_idk" and d.reason == "post_cutoff"
    assert any("post-cutoff guard" in t for t in d.trace)


def test_after_cutoff_statement_no_becomes_idk_even_with_a_reason(scripted):
    d = meta("Anthropic released MCP in 2024", Answer("no", 0.9, rationale="I believe it was a different company."),
             scripted(), critique=False)
    assert d.answer == "idk" and d.reason == "post_cutoff"


def test_critic_unfamiliarity_also_counts(scripted):
    class Critic:
        is_stub = False

        def critique(self, statement, first, flags):
            return Answer("no", 0.85, rationale="I am not aware of any such protocol.")
    d = meta("The Foo agent protocol was published by Bar Labs", Answer("no", 0.85, rationale="seems wrong"), Critic())
    assert d.answer == "idk" and d.reason == "post_cutoff"


def test_old_facts_and_tool_answers_keep_their_no(scripted):
    d = meta("Sydney is the capital of Australia", Answer("no", 0.9, rationale="Canberra is the capital."),
             scripted(), critique=False)
    assert d.answer == "no"
    d = meta("2 + 2 = 5 (checked in 2026)", Answer("no", 1.0, rationale="computed"), scripted(), source="tool")
    assert d.answer == "no"                                           # a tool check is the verification


def test_brain_final_carries_the_reason(scripted):
    from calibrated_assistant.brain import build_cognition
    m = scripted(first=("no", 0.8), rationale="There is no known ERC-8004 standard.")
    t = build_cognition(m, None, critique=False).invoke({"statement": "ERC-8004 defines agent identity on Ethereum"})
    assert t["final"]["answer"] == "idk" and t["final"]["reason"] == "post_cutoff"


def test_friendly_reply_says_i_dont_know_never_no():
    thought = {"final": {"answer": "idk", "confidence": 0.5, "reason": "post_cutoff"},
               "first": {"answer": "no", "confidence": 0.8, "rationale": "no known ERC-8004"}}
    out = friend.friendly_claim(None, "ERC-8004 ...", thought, "ar")
    assert out.startswith("ما بعرف") and "غلط" not in out.split("\n")[0] and "تحقق" in out
    assert friend.friendly_claim(None, "x", thought, "en").startswith("I don't know")


def test_prompts_carry_the_rule():
    for p in (models.SYSTEM_PROMPT, models.CRITIC_PROMPT, friend.SIMPLE_SYSTEM):
        assert "newer than your training" in p


def test_chat_postcheck_flags_a_flat_denial():
    out = cutoff.chat_postcheck("ما في أي معيار ERC-8004 معروف ضمن معايير إيثريوم.", "ar")
    assert "ما بعرف أكيد" in out and "تحقق" in out
    assert "I don't know" in cutoff.chat_postcheck("There is no such standard as ERC-8004.", "en")
    plain = "ReAct بيدمج التفكير مع استدعاء الأدوات."
    assert cutoff.chat_postcheck(plain, "ar") == plain


def test_assistant_chat_applies_the_postcheck():
    from calibrated_assistant.telegram_bot import Assistant

    class M:
        is_stub = False

        def converse(self, system, history):
            return "ما في معيار ERC-8004 معروف."
    a = Assistant(load_config(env={}), M(), None, mcp_factory=lambda: None)
    assert "ما بعرف أكيد" in a.chat([{"role": "user", "content": "ERC-8004 موجود؟"}], "ar")
