"""Tests for persistent markdown memory injection in Othman's normal chat."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from calibrated_assistant import books
from calibrated_assistant import persistent_memory as pm
from calibrated_assistant.persistent_memory import (
    MemoryPathError,
    build_memory_context,
    extract_last_updated,
    extract_pending_section,
    is_pending_approval_query,
    safe_memory_file,
)
from tests.test_telegram import OWNER, FakeLlm, make_bot, upd


def _seed_memory(tmp_path: Path) -> Path:
    mem = tmp_path / "memory"
    proj = mem / "projects"
    proj.mkdir(parents=True)

    (mem / "owner.md").write_text(
        "# ذاكرة المالك — علان عبيد\n\n"
        "آخر تحديث: 26/12/2026.\n\n"
        "## مين هو\n"
        "- علان عبيد، مؤسس QANTS وميزان.\n",
        encoding="utf-8",
    )
    (proj / "qants-mizan.md").write_text(
        "# مشروع QANTS وميزان — الحالة الحالية\n\n"
        "آخر تحديث: 26/12/2026 حوالي 17:20 بتوقيت القدس.\n\n"
        "## جواز عثمان العام على ميزان\n"
        "- انبعت: 55\n"
        "- انحسم: 40\n\n"
        "## ينتظر قرار Allan\n"
        "- PR #22 (تقوية الإرسال اليومي لميزان): مفتوح.\n",
        encoding="utf-8",
    )
    (proj / "othman.md").write_text(
        "# مشروع عثمان — الحالة الحالية\n\n"
        "آخر تحديث: 26/12/2026 حوالي 17:20 بتوقيت القدس.\n\n"
        "## الوضع\n"
        "- مستضاف على othman.wyloza.com.\n\n"
        "## ينتظر قرار Allan\n"
        "- الموافقة على دمج PR #40.\n"
        "- الموافقة على درس المرحلة السادسة 9f60c34d418d.\n",
        encoding="utf-8",
    )
    (proj / "wyloza.md").write_text(
        "# مشروع Wyloza — الحالة الحالية\n\n"
        "آخر تحديث: 26/12/2026.\n\n"
        "## الوضع\n"
        "- Wyloza هو متجر Shopify تبع علان.\n\n"
        "## ينتظر قرار Allan\n",
        encoding="utf-8",
    )
    return mem


# ------------------------------------------------------------------ Req 1: Relevance filtering

def test_unrelated_question_loads_only_owner_md(tmp_path):
    mem = _seed_memory(tmp_path)
    ctx = build_memory_context("شو سعر سهم Apple اليوم؟", memory_dir=mem)
    assert ctx.loaded_files == ["memory/owner.md"]
    assert "ذاكرة المالك" in ctx.prompt
    assert "qants-mizan.md" not in ctx.prompt
    assert "wyloza.md" not in ctx.prompt
    assert not ctx.is_pending_query


def test_mizan_question_loads_owner_and_qants_mizan_only(tmp_path):
    mem = _seed_memory(tmp_path)
    ctx = build_memory_context("شو أرقام ميزان اليوم؟", memory_dir=mem)
    assert ctx.loaded_files == ["memory/owner.md", "memory/projects/qants-mizan.md"]
    assert "انبعت: 55" in ctx.prompt
    assert "wyloza.md" not in ctx.prompt
    assert "PR #40" not in ctx.prompt


def test_wyloza_question_loads_owner_and_wyloza_only(tmp_path):
    mem = _seed_memory(tmp_path)
    ctx = build_memory_context("شو وضع متجر Wyloza؟", memory_dir=mem)
    assert ctx.loaded_files == ["memory/owner.md", "memory/projects/wyloza.md"]
    assert "Shopify" in ctx.prompt
    assert "qants-mizan.md" not in ctx.prompt


def test_dynamic_new_project_matched_without_hardcoding(tmp_path):
    mem = _seed_memory(tmp_path)
    (mem / "projects" / "supermarket.md").write_text(
        "# مشروع السوبرماركت في سلفيت\n\nآخر تحديث: 26/12/2026.\n\n## الوضع\n- شغّال.\n",
        encoding="utf-8",
    )
    ctx = build_memory_context("شو أخبار السوبرماركت في سلفيت؟", memory_dir=mem)
    assert "memory/projects/supermarket.md" in ctx.loaded_files
    assert "memory/projects/qants-mizan.md" not in ctx.loaded_files


# ------------------------------------------------------------------ Req 2: Size cap & explicit warnings

def test_per_file_size_limit_emits_explicit_warning(tmp_path):
    mem = _seed_memory(tmp_path)
    big_text = "# مشروع Wyloza\n\nآخر تحديث: 26/12/2026.\n\n" + ("تفاصيل إضافية عن المتجر. " * 200)
    (mem / "projects" / "wyloza.md").write_text(big_text, encoding="utf-8")

    ctx = build_memory_context("شو وضع Wyloza؟", memory_dir=mem, max_file_chars=300)
    assert any("تجاوز حد الحجم" in w for w in ctx.warnings)
    assert "تنبيه حجم" in ctx.prompt
    assert "300" in ctx.prompt


def test_total_size_cap_emits_explicit_warning(tmp_path):
    mem = _seed_memory(tmp_path)
    ctx = build_memory_context("شو أرقام ميزان اليوم وشو مستني موافقتي؟", memory_dir=mem, max_total_chars=450)
    assert any("الحد الإجمالي" in w for w in ctx.warnings)
    assert "تنبيه حجم إجمالي" in ctx.prompt


# ------------------------------------------------------------------ Req 3: Last-updated date

def test_last_updated_date_surfaced_and_missing_date_warns(tmp_path):
    mem = _seed_memory(tmp_path)
    (mem / "projects" / "undated.md").write_text(
        "# مشروع تجريبي بلا تاريخ\n\n## الوضع\n- رقم: 99\n",
        encoding="utf-8",
    )
    ctx = build_memory_context("شو وضع المشروع تجريبي؟", memory_dir=mem)
    assert any("لا يحتوي على تاريخ" in w for w in ctx.warnings)
    assert "بلا تاريخ" in ctx.prompt
    assert "أي رقم بلا تاريخ لا يُقال بثقة عالية" in ctx.prompt


def test_extract_last_updated_helper():
    assert extract_last_updated("آخر تحديث: 26/12/2026.") == "26/12/2026"
    assert extract_last_updated("Last updated: 2026-12-26") == "2026-12-26"
    assert extract_last_updated("لا يوجد تاريخ هنا") is None


# ------------------------------------------------------------------ Req 4: Conflict precedence

def test_conflict_precedence_rules_in_prompt(tmp_path):
    mem = _seed_memory(tmp_path)
    ctx = build_memory_context("شو أرقام ميزان؟", memory_dir=mem)
    assert "المصدر الحي أولاً > ملف الذاكرة الأحدث تاريخاً > درس المكتبة آخراً" in ctx.prompt
    assert "اذكر التعارض صراحةً" in ctx.prompt


# ------------------------------------------------------------------ Req 5: ينتظر قرار Allan

def test_pending_approval_query_reads_explicit_section_across_projects(tmp_path):
    mem = _seed_memory(tmp_path)
    assert is_pending_approval_query("شو مستني موافقتي؟")
    assert is_pending_approval_query("what is waiting for my approval?")
    assert not is_pending_approval_query("شو سعر سهم Apple؟")

    ctx = build_memory_context("شو مستني موافقتي؟", memory_dir=mem)
    assert ctx.is_pending_query
    assert ctx.loaded_files == ["memory/owner.md"]  # full unrelated project bodies NOT dumped
    assert set(ctx.pending_files) == {
        "memory/projects/othman.md",
        "memory/projects/qants-mizan.md",
        "memory/projects/wyloza.md",
    }
    assert "PR #22" in ctx.prompt
    assert "PR #40" in ctx.prompt
    assert "9f60c34d418d" in ctx.prompt
    assert "فارغ — لا توجد بنود تحت «ينتظر قرار Allan» حسب آخر تحديث 26/12/2026" in ctx.prompt


def test_pending_approval_all_empty_explicit_message(tmp_path):
    mem = tmp_path / "memory"
    proj = mem / "projects"
    proj.mkdir(parents=True)
    (mem / "owner.md").write_text("# المالك\nآخر تحديث: 26/12/2026.\n", encoding="utf-8")
    (proj / "wyloza.md").write_text(
        "# مشروع Wyloza\nآخر تحديث: 26/12/2026.\n\n## ينتظر قرار Allan\n",
        encoding="utf-8",
    )
    ctx = build_memory_context("شو مستني موافقتي؟", memory_dir=mem)
    assert "فارغ في جميع ملفات المشاريع" in ctx.prompt
    assert "26/12/2026" in ctx.prompt


def test_extract_pending_section_helper():
    found, body = extract_pending_section("## الوضع\n- أ\n## ينتظر قرار Allan\n- بند 1\n## نهاية\n- ب")
    assert found and body == "- بند 1"
    found2, body2 = extract_pending_section("## الوضع\n- أ\n## ينتظر قرار Allan\n\n## نهاية\n- ب")
    assert found2 and body2 == ""
    found3, body3 = extract_pending_section("## الوضع\n- أ")
    assert not found3 and body3 == ""


# ------------------------------------------------------------------ Req 6: Security / path boundary & secret guard

def test_path_boundary_rejects_traversal_outside_and_non_md(tmp_path):
    mem = _seed_memory(tmp_path)
    outside = tmp_path / "secret.md"
    outside.write_text("TOP SECRET", encoding="utf-8")
    (mem / "notes.txt").write_text("not markdown", encoding="utf-8")

    with pytest.raises(MemoryPathError):
        safe_memory_file(mem, "../secret.md")
    with pytest.raises(MemoryPathError):
        safe_memory_file(mem, str(outside))
    with pytest.raises(MemoryPathError):
        safe_memory_file(mem, "notes.txt")
    with pytest.raises(MemoryPathError):
        safe_memory_file(mem, "")

    # Symlink inside memory/projects/ pointing outside memory/ must be blocked
    link = mem / "projects" / "escape.md"
    link.symlink_to(outside)
    with pytest.raises(MemoryPathError):
        safe_memory_file(mem, "projects/escape.md")

    ctx = build_memory_context("شو مستني موافقتي؟", memory_dir=mem)
    assert "TOP SECRET" not in ctx.prompt
    assert any("خارج نطاق memory/" in w for w in ctx.warnings)


def test_secret_guard_blocks_file_containing_token(tmp_path):
    mem = _seed_memory(tmp_path)
    # Assembled from pieces so secret scanners never mistake this test fixture for a real credential
    fake_gh = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"
    (mem / "projects" / "wyloza.md").write_text(
        f"# مشروع Wyloza\nآخر تحديث: 26/12/2026.\n\n- token: {fake_gh}\n",
        encoding="utf-8",
    )
    ctx = build_memory_context("شو وضع Wyloza؟", memory_dir=mem)
    assert fake_gh not in ctx.prompt
    assert "memory/projects/wyloza.md" not in ctx.loaded_files
    assert any("تم حجب ملف الذاكرة" in w for w in ctx.warnings)


# ------------------------------------------------------------------ Integration: TelegramBot & books.grounded_answer

def test_telegram_bot_injects_persistent_memory_into_chat(tmp_path):
    mem = _seed_memory(tmp_path)

    class CapturingLlm(FakeLlm):
        def __init__(self):
            super().__init__()
            self.seen_systems: list[str] = []

        def converse(self, system, history):
            self.seen_systems.append(system)
            return "أرقام ميزان حسب آخر تحديث 26/12/2026: انبعت 55 وانحسم 40. [[ثقة: 70]]"

    llm = CapturingLlm()
    bot, api, *_ = make_bot(tmp_path, model=llm)
    bot.memory_dir = mem

    bot.handle_update(upd(1, OWNER, "شو أرقام ميزان اليوم، وشو مستني موافقتي؟"))
    assert llm.seen_systems, "expected assistant.chat to be called"
    sys_prompt = llm.seen_systems[-1]
    assert "memory/owner.md" in sys_prompt
    assert "memory/projects/qants-mizan.md" in sys_prompt
    assert "انبعت: 55" in sys_prompt
    assert "PR #40" in sys_prompt
    assert "المصدر الحي أولاً > ملف الذاكرة الأحدث تاريخاً > درس المكتبة آخراً" in sys_prompt


def test_grounded_answer_receives_persistent_memory_and_precedence(tmp_path):
    mem = _seed_memory(tmp_path)
    ctx = build_memory_context("شو أرقام ميزان اليوم؟", memory_dir=mem)
    captured: list[tuple[str, str]] = []

    class CapturingJsonLlm:
        def complete_json(self, system, user, max_tokens=700):
            captured.append((system, user))
            return json.dumps({
                "answer": "حسب ملف الذاكرة بتاريخ 26/12/2026: انبعت 55 وانحسم 40 (خلافاً لدرس 25/12).",
                "confidence": 0.72,
                "enough": True,
                "citations": [{"book_id": "b1", "locator": "p.1"}],
            }, ensure_ascii=False)

    hit = books.Hit("b1", "تعديل من Allan (25/12/2026)", "p.1", "انبعت 50 وانحسم 39 على ميزان", 5.0, 0)
    res = books.grounded_answer(CapturingJsonLlm(), "شو أرقام ميزان اليوم؟", [hit], memory_context=ctx.prompt)
    assert not res.idk
    assert captured
    sys_p, user_p = captured[0]
    assert "PERSISTENT MEMORY PROVIDED" in sys_p
    assert "live source > newest memory file > library lesson" in sys_p
    assert "memory/projects/qants-mizan.md" in user_p
    assert "انبعت: 55" in user_p


# ------------------------------------------------------------------ Phase 1 Hardening Tests

def test_pure_pending_approval_query_skips_full_project_bodies_even_when_project_named(tmp_path):
    mem = _seed_memory(tmp_path)
    assert pm.is_pure_pending_approval_query("شو مستني موافقتي؟")
    assert pm.is_pure_pending_approval_query("شو مستني موافقتي على عثمان؟")
    assert pm.is_pure_pending_approval_query("pending approvals")
    assert not pm.is_pure_pending_approval_query("شو أرقام ميزان اليوم، وشو مستني موافقتي؟")

    ctx = build_memory_context("شو مستني موافقتي على عثمان؟", memory_dir=mem)
    assert ctx.is_pending_query
    assert ctx.is_pure_pending_query
    assert ctx.loaded_files == ["memory/owner.md"]
    assert "PR #40" in ctx.prompt
    assert "9f60c34d418d" in ctx.prompt
    # Full project status body must NOT be dumped for a pure approval query
    assert "مستضاف على othman.wyloza.com" not in ctx.prompt
    assert "أجب حصراً من قسم «ينتظر قرار Allan»" in ctx.prompt


def test_pure_pending_approval_query_never_pulls_library_papers_in_telegram_bot(tmp_path):
    mem = _seed_memory(tmp_path)

    class CapturingLlm(FakeLlm):
        def __init__(self):
            super().__init__()
            self.seen_systems: list[str] = []

        def converse(self, system, history):
            self.seen_systems.append(system)
            return "المعلّق حالياً حسب آخر تحديث 26/12/2026: PR #40 ودرس 9f60c34d418d وPR #22. [[ثقة: 75]]"

    llm = CapturingLlm()
    bot, api, *_ = make_bot(tmp_path, model=llm)
    bot.memory_dir = mem

    # Simulate library search returning an unrelated high-scoring research paper
    paper_hit = books.Hit("paper1", "Generative Agents (Park et al., 2023)", "p.1", "agents memory", 9.5, 0)
    bot._knowledge_hits = lambda q, min_note_overlap=2: [paper_hit]

    # Direct _try_book_answer call must also return None for pure approval queries
    assert bot._try_book_answer("شو مستني موافقتي؟", "ar") is None

    bot.handle_update(upd(1, OWNER, "شو مستني موافقتي؟"))
    reply = api.texts()[-1]
    assert "Generative Agents" not in reply
    assert "PR #40" in reply
    assert "9f60c34d418d" in reply
    assert "PR #22" in reply
    assert "مستضاف على othman.wyloza.com" not in reply
    # Deterministic rendering: LLM is never called to summarize or drop pending items
    assert not llm.seen_systems
    assert "⚖️ ثقة " in reply


def test_detect_memory_conflicts_flags_numeric_and_status_differences(tmp_path):
    mem = _seed_memory(tmp_path)
    ctx = build_memory_context("شو أرقام ميزان اليوم؟", memory_dir=mem)

    older_lesson = books.Hit(
        "lesson1",
        "تعديل من Allan (25/12/2026)",
        "p.1",
        "أرقام ميزان: انبعت 50 وانحسم 39 والتغطية 42%.",
        5.0,
        0,
    )
    unrelated_paper = books.Hit(
        "paper2",
        "Chain-of-Thought Prompting (Wei et al., 2022)",
        "p.4",
        "Arithmetic reasoning improves with step by step prompts.",
        5.0,
        0,
    )

    conflicts = pm.detect_memory_conflicts(ctx.prompt, [older_lesson, unrelated_paper])
    assert len(conflicts) == 1
    assert "memory/projects/qants-mizan.md" in conflicts[0]
    assert "تعديل من Allan (25/12/2026)" in conflicts[0]
    assert "اختلاف أرقام" in conflicts[0]

    # Status conflict: memory says PR #41 merged, lesson says PR #41 open
    (mem / "projects" / "othman.md").write_text(
        "# مشروع عثمان\n\nآخر تحديث: 26/12/2026.\n\n## الوضع\n- PR #41 مدموج ومنشور.\n",
        encoding="utf-8",
    )
    ctx2 = build_memory_context("شو وضع عثمان وPR #41؟", memory_dir=mem)
    stale_hit = books.Hit("lesson2", "سجل عثمان القديم (25/12/2026)", "p.1", "مشروع عثمان: PR #41 مفتوح وغير مدموج.", 5.0, 0)
    status_conflicts = pm.detect_memory_conflicts(ctx2.prompt, [stale_hit])
    assert status_conflicts
    assert "اختلاف في الحالة" in status_conflicts[0]


def test_grounded_answer_injects_conflict_prompt_and_enforces_explicit_disclosure(tmp_path):
    mem = _seed_memory(tmp_path)
    ctx = build_memory_context("شو أرقام ميزان اليوم؟", memory_dir=mem)
    captured: list[tuple[str, str]] = []

    class SilentLlm:
        def complete_json(self, system, user, max_tokens=700):
            captured.append((system, user))
            # Model forgets to mention the conflict
            return json.dumps({
                "answer": "انبعت 55 وانحسم 40 حسب تحديث 26/12/2026.",
                "confidence": 0.72,
                "enough": True,
                "citations": [{"book_id": "b1", "locator": "p.1"}],
            }, ensure_ascii=False)

    hit = books.Hit("b1", "درس ميزان (25/12/2026)", "p.1", "أرقام ميزان: انبعت 50 وانحسم 39.", 5.0, 0)
    res = books.grounded_answer(SilentLlm(), "شو أرقام ميزان اليوم؟", [hit], memory_context=ctx.prompt)
    assert not res.idk
    assert "تنبيه تعارض بين الذاكرة الدائمة والمكتبة" in captured[0][1]
    # Even though SilentLlm didn't mention the conflict, ensure_conflict_mentioned enforces disclosure
    assert "تعارض غير محسوم من مصدر حي: الذاكرة (memory/projects/qants-mizan.md، بتاريخ" in res.answer
    assert "مقابل المكتبة (" in res.answer
    assert "لم يُفحص مصدر حي، فتم ترجيح ملف الذاكرة الأحدث على درس المكتبة." in res.answer
    assert "المصدر الحي" not in res.answer

    # A vague acknowledgment without the exact «الذاكرة (...، بتاريخ ...): ... مقابل المكتبة (...)» form
    # still gets the structured comparison line appended (once).
    conflicts = ["اختلاف أرقام — الذاكرة (memory/projects/qants-mizan.md، بتاريخ 26/12/2026): انبعت 55 "
                 "مقابل المكتبة («درس»): انبعت 50"]
    vague = pm.ensure_conflict_mentioned("حسب ملف الذاكرة 55، خلافاً لدرس المكتبة الذي ذكر 50.", conflicts)
    assert vague.count("تعارض غير محسوم من مصدر حي:") == 1
    assert "الذاكرة (memory/projects/qants-mizan.md، بتاريخ 26/12/2026): انبعت 55 مقابل المكتبة («درس»): انبعت 50" in vague

    # If the model ALREADY emitted the exact comparison form, do not duplicate the comparison
    already = pm.ensure_conflict_mentioned(
        "تعارض: الذاكرة (memory/projects/qants-mizan.md، بتاريخ 26/12/2026): انبعت 55 "
        "مقابل المكتبة («درس»): انبعت 50. لم يُفحص مصدر حي في هذا الرد، فتُرجّح الذاكرة الأحدث على درس المكتبة.",
        conflicts,
    )
    assert "تعارض غير محسوم من مصدر حي:" not in already
    assert already.count("مقابل المكتبة") == 1


def test_secret_guard_blocks_bearer_generic_token_password_private_key_and_card(tmp_path):
    # Assembled dynamically so secret scanners don't flag test fixtures
    cases = [
        ("bearer", "Authorization: Bearer " + "AbCdEf0123456789XyZ_secret"),
        ("generic_token", "api_key=" + "super_secret_value_998877"),
        ("password", "password: " + "MySecretPass99!"),
        ("private_key", "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIE..."),
        ("card_16", "4111 " + "1111 1111 1111"),
        ("card_13", "4222" + "222222222"),
    ]
    for label, secret_line in cases:
        sub = tmp_path / label
        mem = _seed_memory(sub)
        (mem / "projects" / "wyloza.md").write_text(
            f"# مشروع Wyloza\nآخر تحديث: 26/12/2026.\n\n- note: {secret_line}\n",
            encoding="utf-8",
        )
        ctx = build_memory_context("شو وضع Wyloza؟", memory_dir=mem)
        assert "memory/projects/wyloza.md" in ctx.blocked_files, f"failed to block {label}"
        assert "memory/projects/wyloza.md" not in ctx.loaded_files, f"loaded blocked {label}"
        assert secret_line not in ctx.prompt, f"leaked {label} in prompt"
        assert all(secret_line not in w for w in ctx.warnings), f"leaked {label} in warnings"
        assert any("تم حجب ملف الذاكرة" in w for w in ctx.warnings)


def test_symlinked_projects_dir_escaping_memory_is_blocked(tmp_path):
    outside = tmp_path / "outside_projects"
    outside.mkdir()
    (outside / "leak.md").write_text("# Leak\nآخر تحديث: 26/12/2026.\nTOP SECRET", encoding="utf-8")

    mem = tmp_path / "memory"
    mem.mkdir()
    (mem / "owner.md").write_text("# المالك\nآخر تحديث: 26/12/2026.\n", encoding="utf-8")
    (mem / "projects").symlink_to(outside)

    ctx = build_memory_context("شو مستني موافقتي؟", memory_dir=mem)
    assert "TOP SECRET" not in ctx.prompt
    assert any("خارج نطاق memory/" in w for w in ctx.warnings)


def test_size_limits_populate_metadata_and_emit_explicit_counts(tmp_path):
    mem = _seed_memory(tmp_path)
    big_text = "# مشروع Wyloza\n\nآخر تحديث: 26/12/2026.\n\n" + ("تفاصيل إضافية عن المتجر. " * 150)
    (mem / "projects" / "wyloza.md").write_text(big_text, encoding="utf-8")

    ctx_file = build_memory_context("شو وضع Wyloza؟", memory_dir=mem, max_file_chars=250)
    assert "memory/projects/wyloza.md" in ctx_file.truncated_files
    assert any("250" in w and "تجاوز حد الحجم" in w for w in ctx_file.warnings)

    ctx_total = build_memory_context("شو أرقام ميزان اليوم وشو مستني موافقتي؟", memory_dir=mem, max_total_chars=450)
    assert ctx_total.total_truncated is True
    assert ctx_total.total_chars > 450
    assert any(f"{ctx_total.total_chars} > 450" in w for w in ctx_total.warnings)
    assert "تم القص عند الحد الإجمالي" in ctx_total.prompt


# ------------------------------------------------------------------ Phase 1 Completion Tests (t566u)

def test_pending_approvals_counts_and_matches_every_item_one_to_one(tmp_path):
    mem = tmp_path / "memory"
    (mem / "projects").mkdir(parents=True)
    (mem / "owner.md").write_text("# المالك\nآخر تحديث: 26/12/2026.\n- علان عبيد\n", encoding="utf-8")

    othman_items = [
        "دمج PR #40 في مشروع عثمان (fix/othman-self-intro) — مفتوح 26/12/2026",
        "الموافقة على درس المرحلة 6 (9f60c34d418d) في مكتبة عثمان",
        "قرار تفعيل أو إبقاء التعلم الذاتي (Self-Learning) والرادار (Radar) مطفئين",
        "حذف بقايا /opt/othman-stage-v12 من السيرفر بعد التأكد",
    ]
    mizan_items = [
        "دمج PR #22 في مشروع QANTS وميزان",
        "الوصول لـ50 إجابة محلولة على ميزان لفتح التقييم العلني",
    ]
    # Include a large status section exceeding MAX_FILE_CHARS to ensure pending items are NEVER truncated
    filler = ("ملاحظة حالة تشغيلية طويلة عن السيرفر. " * 200)
    (mem / "projects" / "othman.md").write_text(
        "# مشروع عثمان\n\nآخر تحديث: 26/12/2026 21:00.\n\n## الحالة\n"
        + filler
        + "\n\n## ينتظر قرار Allan\n"
        + "\n".join(f"- {it}" for it in othman_items)
        + "\n",
        encoding="utf-8",
    )
    (mem / "projects" / "qants-mizan.md").write_text(
        "# مشروع QANTS وميزان\n\nآخر تحديث: 26/12/2026 17:20.\n\n## ينتظر قرار Allan\n"
        + "\n".join(f"- {it}" for it in mizan_items)
        + "\n",
        encoding="utf-8",
    )
    (mem / "projects" / "wyloza.md").write_text(
        "# مشروع Wyloza\n\nآخر تحديث: 26/12/2026.\n\n## ينتظر قرار Allan\n\n",
        encoding="utf-8",
    )

    all_expected = othman_items + mizan_items
    ctx = build_memory_context("شو مستني موافقتي؟", memory_dir=mem)
    assert ctx.is_pure_pending_query
    collected = [item for grp in ctx.pending_groups for item in grp.items]
    assert len(collected) == len(all_expected) == 6
    assert collected == all_expected

    bot, api, *_ = make_bot(tmp_path, model=FakeLlm())
    bot.memory_dir = mem
    bot.handle_update(upd(1, OWNER, "شو مستني موافقتي؟"))
    reply = api.texts()[-1]

    # Count rendered bullets and verify 1-to-1 match with every single item
    rendered_bullets = [ln[2:].strip() for ln in reply.splitlines() if ln.startswith("- ")]
    assert len(rendered_bullets) == len(all_expected) == 6
    assert rendered_bullets == all_expected
    assert "الوصول لـ50 إجابة محلولة" in reply
    assert "/opt/othman-stage-v12" in reply
    # Calibrated confidence (0.85 -> 0.5 + 0.672 * 0.35 = 0.7352 -> 74%)
    assert "⚖️ ثقة 74٪" in reply


def test_matched_metric_conflict_compares_only_same_metrics_never_unrelated_numbers(tmp_path):
    mem = tmp_path / "memory"
    (mem / "projects").mkdir(parents=True)
    (mem / "owner.md").write_text("# المالك\nآخر تحديث: 26/12/2026.\n", encoding="utf-8")
    (mem / "projects" / "qants-mizan.md").write_text(
        "# مشروع QANTS وميزان\n\nآخر تحديث: 26/12/2026 17:20.\n\n"
        "## أرقام ميزان\n"
        "- انبعت: 55\n- انحسم: 40\n- التغطية: 45%\n- الدقة: 55.6% (10 من 18)\n"
        "- متوسط الثقة: 68.1%\n- Brier: 0.2221\n- ECE: 0.1782\n",
        encoding="utf-8",
    )
    ctx = build_memory_context("شو آخر أرقامي على ميزان اليوم؟", memory_dir=mem)

    hit = books.Hit(
        "lesson_mizan",
        "Lesson: تعديل من Allan: معايرة الثقة والتحقق من المصادر (25/12/2026)",
        "p.1",
        "أرقام ميزان السابقة (25/12/2026): انبعت 50، انحسم 39، التغطية 46.2%، الدقة 56%، متوسط الثقة 68%، "
        "Brier 0.2221، ECE 0.1782، وفي 12 ملاحظة إضافية.",
        6.0,
        0,
    )
    conflicts = pm.detect_memory_conflicts(ctx.prompt, [hit])
    assert len(conflicts) == 1
    c = conflicts[0]
    # Matched metrics compared cleanly side-by-side
    assert "الذاكرة (memory/projects/qants-mizan.md، بتاريخ 26/12/2026 17:20):" in c
    assert "انبعت 55، انحسم 40، التغطية 45%" in c
    assert "مقابل المكتبة (" in c
    assert "انبعت 50، انحسم 39، التغطية 46.2%" in c
    # Equal metrics (0.1782, 0.2221) and unrelated raw numbers (12, 10, 17, 20) must NEVER appear
    assert "0.1782" not in c
    assert "0.2221" not in c
    assert " 12" not in c and "12،" not in c
    assert "17،" not in c and " 20،" not in c and " 10،" not in c

    # Unrelated unlabeled raw numbers with NO shared differing named metric must not fabricate a conflict
    unrelated_hit = books.Hit("lesson_other", "ملاحظة ميزان (26/12/2026)", "p.1", "ميزان يحتاج 12 خطوة تقنية.", 5.0, 0)
    assert pm.detect_memory_conflicts(ctx.prompt, [unrelated_hit]) == []


def test_mizan_calibrator_alpha_0672_and_unresolved_conflict_cap(tmp_path):
    from calibrated_assistant import calibration
    from calibrated_assistant.config import load_config
    from calibrated_assistant.telegram_bot import Assistant

    assert calibration.MIZAN_ALPHA == 0.672
    assert calibration.UNRESOLVED_CONFLICT_CAP == 0.70
    assert calibration.calibrate_confidence(0.90) == pytest.approx(0.7688, abs=1e-4)
    assert calibration.calibrate_confidence(0.95) == pytest.approx(0.8024, abs=1e-4)
    assert calibration.calibrate_confidence(0.50) == 0.5
    assert calibration.calibrate_confidence(0.95, cap=calibration.UNRESOLVED_CONFLICT_CAP) == 0.70

    # Chat path applies α = 0.672 (90% -> 77%, 95% -> 80%)
    class ChatModel:
        is_stub = False
        def __init__(self, reply):
            self.reply = reply
        def converse(self, system, history):
            return self.reply

    a90 = Assistant(load_config(env={}), ChatModel("جواب تجريبي.\n[[ثقة: 90]]"), None, mcp_factory=lambda: None)
    out90 = a90.chat([{"role": "user", "content": "سؤال"}], "ar")
    assert out90.endswith("⚖️ ثقة 77٪") and a90.last_confidence == 0.77

    a95 = Assistant(load_config(env={}), ChatModel("جواب تجريبي.\n[[ثقة: 95]]"), None, mcp_factory=lambda: None)
    out95 = a95.chat([{"role": "user", "content": "سؤال"}], "ar")
    assert out95.endswith("⚖️ ثقة 80٪") and a95.last_confidence == 0.80

    # Grounded answer with memory_context and NO conflict applies α = 0.672 (0.90 -> 0.7688)
    mem = _seed_memory(tmp_path)
    ctx = build_memory_context("شو أرقام ميزان اليوم؟", memory_dir=mem)

    class HighConfLlm:
        def __init__(self, conf):
            self.conf = conf
        def complete_json(self, system, user, max_tokens=700):
            return json.dumps({
                "answer": "انبعت 55 وانحسم 40 والتغطية 45% حسب آخر تحديث 26/12/2026.",
                "confidence": self.conf,
                "enough": True,
                "citations": [{"book_id": "b1", "locator": "p.1"}],
            }, ensure_ascii=False)

    same_hit = books.Hit("b1", "تقرير ميزان (26/12/2026)", "p.1", "انبعت 55 وانحسم 40 والتغطية 45%.", 5.0, 0)
    res_no_conflict = books.grounded_answer(HighConfLlm(0.90), "شو أرقام ميزان اليوم؟", [same_hit], memory_context=ctx.prompt)
    assert not res_no_conflict.idk
    assert res_no_conflict.confidence == pytest.approx(0.7688, abs=1e-4)

    # Grounded answer with an UNRESOLVED conflict caps confidence at <= 0.70 even when model says 0.95
    conflict_hit = books.Hit("b1", "درس ميزان (25/12/2026)", "p.1", "أرقام ميزان: انبعت 50 وانحسم 39 والتغطية 46.2%.", 5.0, 0)
    res_conflict = books.grounded_answer(HighConfLlm(0.95), "شو أرقام ميزان اليوم؟", [conflict_hit], memory_context=ctx.prompt)
    assert not res_conflict.idk
    assert res_conflict.confidence <= 0.70
    assert res_conflict.confidence == 0.70
    assert "انبعت 55" in res_conflict.answer and "انبعت 50" in res_conflict.answer


# ------------------------------------------------------------------ t569u: no fake «المصدر الحي» label

LIVE_TEST2_OUTPUT = (
    "آخر أرقام المصدر الحي (26/12/2026 17:20) انبعت 55، انحسم 40، دقة 55.6%، ثقة 68.1%، تغطية 45%، "
    "Brier 0.2221، خطأ المعايرة 0.1782، ولا أخطاء بثقة عالية. درس تعديل من Allan (25/12) كان انبعت 50، "
    "انحسم 39، تغطية 46.2%، فبنفضّل الأرقام الحية لأنها أحدث. الذاكرة (memory/projects/qants-mizan.md) "
    "بتأكد الأرقام الحية (55/40) وتتفوق على درس المكتبة. حسب أولوية المصادر نختار المصدر الحي > الذاكرة > المكتبة."
)


def _mizan_conflict_fixture(tmp_path):
    mem = tmp_path / "memory"
    (mem / "projects").mkdir(parents=True)
    (mem / "owner.md").write_text("# المالك\nآخر تحديث: 26/12/2026.\n", encoding="utf-8")
    (mem / "projects" / "qants-mizan.md").write_text(
        "# مشروع QANTS وميزان\n\nآخر تحديث: 26/12/2026 17:20.\n\n"
        "## أرقام ميزان\n"
        "- انبعت: 55\n- انحسم: 40\n- التغطية: 45%\n- الدقة: 55.6% (10 من 18)\n"
        "- متوسط الثقة: 68.1%\n- Brier: 0.2221\n- ECE: 0.1782\n",
        encoding="utf-8",
    )
    ctx = build_memory_context("شو آخر أرقامي على ميزان اليوم؟", memory_dir=mem)
    hit = books.Hit(
        "lesson_mizan",
        "Lesson: تعديل من Allan: معايرة الثقة والتحقق من المصادر (25/12/2026)",
        "p.1",
        "أرقام ميزان السابقة (25/12/2026): انبعت 50، انحسم 39، التغطية 46.2%، الدقة 56%، متوسط الثقة 68%، "
        "Brier 0.2221، ECE 0.1782.",
        6.0,
        0,
    )
    return ctx, hit


def test_conflict_prompt_forbids_calling_memory_a_live_source(tmp_path):
    ctx, hit = _mizan_conflict_fixture(tmp_path)
    conflicts = pm.detect_memory_conflicts(ctx.prompt, [hit])
    assert conflicts
    prompt = pm.format_conflict_prompt(conflicts)
    assert "لم يُجلب ولم يُفحص أي مصدر حي في هذا الرد" in prompt
    assert "ممنوع تسميتها «المصدر الحي» أو «الأرقام الحية»" in prompt
    assert "الذاكرة (<path>، بتاريخ <date>): <matched metrics> مقابل المكتبة (<source>): <matched metrics>" in prompt
    assert "لم يُفحص مصدر حي في هذا الرد، فتُرجّح الذاكرة الأحدث على درس المكتبة" in prompt


def test_live_test2_fake_live_source_label_is_rewritten_and_exact_comparison_added(tmp_path):
    from calibrated_assistant import calibration
    ctx, hit = _mizan_conflict_fixture(tmp_path)
    captured: list[str] = []

    class LiveTest2Llm:
        def complete_json(self, system, user, max_tokens=700):
            captured.append(user)
            return json.dumps({
                "answer": LIVE_TEST2_OUTPUT,
                "confidence": 0.95,
                "enough": True,
                "citations": [{"book_id": "lesson_mizan", "locator": "p.1"}],
            }, ensure_ascii=False)

    res = books.grounded_answer(LiveTest2Llm(), "شو آخر أرقامي على ميزان اليوم؟", [hit], memory_context=ctx.prompt)
    assert not res.idk
    assert "ممنوع تسميتها «المصدر الحي»" in captured[0]
    ans = res.answer
    # Never claims the memory figures are «المصدر الحي» or «الأرقام الحية»
    assert "المصدر الحي" not in ans
    assert "الأرقام الحية" not in ans
    assert "أرقام حية" not in ans
    assert not pm.has_false_live_source_claim(ans)
    assert ans.startswith("آخر أرقام ملف الذاكرة (26/12/2026 17:20)")
    # Exact structured comparison with matched metrics only, memory dated vs library dated
    expected = (
        "تعارض غير محسوم من مصدر حي: الذاكرة (memory/projects/qants-mizan.md، بتاريخ 26/12/2026 17:20): "
        "انبعت 55، انحسم 40، التغطية 45%، "
    )
    assert expected in ans
    mem_side, lib_side = ans.split(expected, 1)[1].split("مقابل المكتبة (", 1)
    assert "انبعت 50، انحسم 39، التغطية 46.2%" in lib_side
    # Only metrics named on both sides are compared (matched metrics), never unrelated raw numbers
    assert "الدقة 55.6%" in mem_side and "الدقة 56%" in lib_side
    assert "لم يُفحص مصدر حي، فتم ترجيح ملف الذاكرة الأحدث على درس المكتبة." in ans
    # Confidence: α = 0.672 applied, capped at 0.70 for an unresolved conflict
    assert res.confidence <= 0.70
    assert res.confidence == calibration.calibrate_confidence(0.95, cap=calibration.UNRESOLVED_CONFLICT_CAP)


def test_sanitize_keeps_negated_live_source_statements():
    for honest in (
        "لم يُفحص مصدر حي في هذا الرد.",
        "لم يُفحص المصدر الحي.",
        "تعارض غير محسوم من مصدر حي: ...",
        "لا يوجد مصدر حي مفحوص.",
    ):
        assert pm.sanitize_false_live_source_claims(honest) == honest
    assert pm.sanitize_false_live_source_claims("آخر أرقام المصدر الحي") == "آخر أرقام ملف الذاكرة"
    assert pm.sanitize_false_live_source_claims("بنفضّل الأرقام الحية") == "بنفضّل أرقام ملف الذاكرة"


# ------------------------------------------------------------------ t571u: shorten() must not collapse the conflict line

PR44_LIVE_TEST2_OUTPUT = (
    "آخر أرقامك: انبعت 55، انحسم 40 (جاوبت 18، قلت «ما بعرف» على 22).\n"
    "في تعارض بين الذاكرة (memory/projects/qants-mizan.md, 26/12/2026 17:20) والمكتبة "
    "(Lesson: تعديل من Allan 25/12/2026)؛ الذاكرة 55/40، المكتبة 50/39.\n"
    "متوسط الثقة بالذاكرة 68.1%، بالمكتبة 90%، بس الذاكرة أحدث فاخدناها.\n"
    "خلاصة: نفضّ الاختلاف ونستعمل ملف الذاكرة الأخير."
)


def test_full_path_shorten_cannot_collapse_exact_conflict_comparison(tmp_path):
    """grounded_answer() -> friendly_book_answer(): a shorten() rewrite that collapses the comparison
    to «الذاكرة 55/40، المكتبة 50/39» must not remove the verbatim deterministic line."""
    from calibrated_assistant import calibration, friend
    from calibrated_assistant.templates import template_for

    ctx, hit = _mizan_conflict_fixture(tmp_path)

    class GroundedLlm:
        def complete_json(self, system, user, max_tokens=700):
            return json.dumps({
                # Long enough that the body WITHOUT the conflict line still exceeds shorten()'s 330-char limit,
                # so the rewrite really runs (as it did live, on the 4-line answer).
                "answer": PR44_LIVE_TEST2_OUTPUT + "\\n" + "وتفاصيل إضافية عن سجل ميزان وطريقة حساب الأرقام. " * 4,
                "confidence": 0.95,
                "enough": True,
                "citations": [{"book_id": "lesson_mizan", "locator": "p.1"}],
            }, ensure_ascii=False)

    question = "شو آخر أرقامي على ميزان اليوم؟"
    res = books.grounded_answer(GroundedLlm(), question, [hit], memory_context=ctx.prompt,
                                calibrate_alpha=calibration.MIZAN_ALPHA)
    assert not res.idk
    _, conflict_lines = friend.split_conflict_lines(res.answer)
    exact = [ln for ln in conflict_lines if pm._EXACT_COMPARISON_RE.search(ln)]
    assert exact, res.answer

    class CollapsingShortenLlm:
        calls = 0

        def converse(self, system, history):
            CollapsingShortenLlm.calls += 1
            # The live failure: the rewrite drops the exact form and relabels memory figures as live.
            return ("آخر أرقام المصدر الحي: انبعت 55، انحسم 40.\n"
                    "في تعارض بين الذاكرة والمكتبة؛ الذاكرة 55/40، المكتبة 50/39.\n"
                    "الذاكرة أحدث فاخدناها.\n"
                    "خلاصة: نستعمل ملف الذاكرة الأخير.")

    kind = template_for(question)[0]
    out = friend.friendly_book_answer(res, {"lesson_mizan": hit.title}, "ar", CollapsingShortenLlm(), kind=kind)
    assert out is not None
    # The rewrite really ran on this path (otherwise the test would prove nothing).
    assert kind not in ("list", "steps", "analysis")
    assert CollapsingShortenLlm.calls >= 1
    for ln in exact:
        assert ln in out, out
    import re
    m = re.search(
        r"الذاكرة \(memory/projects/qants-mizan\.md، بتاريخ 26/12/2026 17:20\): ([^\n]*?)مقابل المكتبة \(([^\n]*?)\): ([^\n]*)",
        out,
    )
    assert m, out
    for metric in ("انبعت 55", "انحسم 40", "التغطية 45%"):
        assert metric in m.group(1), out
    for metric in ("انبعت 50", "انحسم 39", "التغطية 46.2%"):
        assert metric in m.group(3), out
    assert not pm.has_false_live_source_claim(out), out
    assert "المصدر الحي" not in out and "الأرقام الحية" not in out
    # α = 0.672 and the unresolved-conflict cap: 95% -> 70%
    assert res.confidence <= 0.70
    assert "ثقة 70٪" in out, out


def test_shorten_without_model_keeps_conflict_line_verbatim():
    from calibrated_assistant import friend

    line = (
        "تعارض غير محسوم من مصدر حي: الذاكرة (memory/projects/qants-mizan.md، بتاريخ 26/12/2026 17:20): "
        "انبعت 55، انحسم 40، التغطية 45% مقابل المكتبة («درس» (25/12/2026)): انبعت 50، انحسم 39، التغطية 46.2%. "
        "لم يُفحص مصدر حي، فتم ترجيح ملف الذاكرة الأحدث على درس المكتبة."
    )
    long = "جملة طويلة عن أرقام ميزان وتفاصيلها. " * 20
    out = friend.shorten(None, long + "\n" + line)
    assert line in out
    assert friend.shorten(None, "قصير بلا تعارض") == "قصير بلا تعارض"


# ------------------------------------------------------------------ live Test 2 after PR #45: exact form, but التغطية omitted

PR45_LIVE_TEST2_OUTPUT = (
    "آخر أرقامك على ميزان (حسب ملف الذاكرة memory/projects/qants-mizan.md، آخر تحديث 26/12/2026 حوالي 17:20 "
    "بتوقيت القدس): انبعت 55، انحسم 40، دقة 55.6%، متوسط الثقة 68.1%، تغطية 45%، Brier 0.2221، "
    "خطأ المعايرة 0.1782، ولا أخطاء بثقة عالية.\n"
    "الذاكرة (memory/projects/qants-mizan.md، بتاريخ 26/12/2026): انبعت 55، انحسم 40 مقابل المكتبة "
    "(«Lesson: تعديل من Allan: معايرة الثقة والتحقق من المصادر (25/12/2026)»): انبعت 50، انحسم 39. "
    "لم يُفحص مصدر حي في هذا الرد، فتُرجّح الذاكرة الأحدث على درس المكتبة."
)


def test_exact_form_conflict_line_missing_coverage_is_replaced_by_complete_line(tmp_path):
    """The model wrote the exact dated form but only انبعت/انحسم. The incomplete line must be replaced
    in place by the single complete deterministic line, which includes التغطية 45% vs 46.2%, and that
    line must survive friend.shorten() / friendly_book_answer() verbatim."""
    import re
    from calibrated_assistant import calibration, friend
    from calibrated_assistant.templates import template_for

    ctx, hit = _mizan_conflict_fixture(tmp_path)
    conflicts = pm.detect_memory_conflicts(ctx.prompt, [hit])
    assert conflicts
    deterministic = pm.conflict_comparison_line(conflicts)

    class LiveTest2Llm:
        def complete_json(self, system, user, max_tokens=700):
            return json.dumps({
                "answer": PR45_LIVE_TEST2_OUTPUT,
                "confidence": 0.95,
                "enough": True,
                "citations": [{"book_id": "lesson_mizan", "locator": "p.1"}],
            }, ensure_ascii=False)

    question = "شو آخر أرقامي على ميزان اليوم؟"
    res = books.grounded_answer(LiveTest2Llm(), question, [hit], memory_context=ctx.prompt,
                                calibrate_alpha=calibration.MIZAN_ALPHA)
    assert not res.idk
    assert deterministic in res.answer, res.answer
    # the incomplete model line is gone, and there is exactly one comparison
    assert "بتاريخ 26/12/2026): انبعت 55، انحسم 40 مقابل المكتبة" not in res.answer
    assert res.answer.count("مقابل المكتبة") == 1, res.answer

    class CollapsingShortenLlm:
        calls = 0

        def converse(self, system, history):
            CollapsingShortenLlm.calls += 1
            return ("آخر أرقامك: انبعت 55، انحسم 40.\n"
                    "الذاكرة 55/40، المكتبة 50/39.\n"
                    "الذاكرة أحدث فاخدناها.")

    kind = template_for(question)[0]
    out = friend.friendly_book_answer(res, {"lesson_mizan": hit.title}, "ar", CollapsingShortenLlm(), kind=kind)
    assert out is not None
    assert kind not in ("list", "steps", "analysis")
    assert deterministic in out, out
    assert out.count("مقابل المكتبة") == 1, out
    m = re.search(
        r"الذاكرة \(memory/projects/qants-mizan\.md، بتاريخ [^)]*\): ([^\n]*?)مقابل المكتبة \((.*)\): ([^\n]*)",
        out,
    )
    assert m, out
    for metric in ("انبعت 55", "انحسم 40", "التغطية 45%"):
        assert metric in m.group(1), out
    for metric in ("انبعت 50", "انحسم 39", "التغطية 46.2%"):
        assert metric in m.group(3), out
    assert "المصدر الحي" not in out and "الأرقام الحية" not in out
    assert not pm.has_false_live_source_claim(out), out
    assert res.confidence <= 0.70
    assert res.confidence == calibration.calibrate_confidence(0.95, cap=calibration.UNRESOLVED_CONFLICT_CAP)


def test_complete_exact_form_conflict_line_is_left_unchanged():
    conflicts = ["اختلاف أرقام — الذاكرة (memory/projects/qants-mizan.md، بتاريخ 26/12/2026): انبعت 55 "
                 "مقابل المكتبة («درس»): انبعت 50"]
    already = (
        "تعارض: الذاكرة (memory/projects/qants-mizan.md، بتاريخ 26/12/2026): انبعت 55 "
        "مقابل المكتبة («درس»): انبعت 50. لم يُفحص مصدر حي في هذا الرد، فتُرجّح الذاكرة الأحدث على درس المكتبة."
    )
    assert pm.ensure_conflict_mentioned(already, conflicts) == already


# ------------------------------------------------------------------ t576u: possessive metrics and false-positive conflicts

# Texts copied read-only from Othman's live library and memory on 27/12/2026.
VPS_LESSON_ALLAN_2512 = (
    "# تعديل من Allan: معايرة الثقة والتحقق من المصادر (25/12/2026) تعديل لعثمان — من Allan، 2026-12-25 "
    "أرقامك على ميزان نسخة 1.2 حتى اليوم: انبعت 50، انحسم 39، جاوبت على 18 وقلت \"ما بعرف\" على 21، "
    "دقتك 55.6% ومتوسط ثقتك 68.1% وتغطيتك 46.2% وBrier 0.2221 وغلط بثقة عالية صفر. "
    "المشكلة مش إنك بتغلط، المشكلة تنتين: 1. ثقتك أعلى من دقتك بحوالي 12 نقطة. لما تقول 68% إنت بتصيب 56%، "
    "فثقتك مش قياس، هي نبرة. - كل أسبوع راجع أرقامك على ميزان: الدقة، التغطية، متوسط الثقة، وغلطات الثقة العالية، "
    "واكتب لي شو تغيّر وليش."
)
VPS_LESSON_LEDGER_2 = (
    "ن السلسلة ومن تطابق كل فتح مع التزامه. ## المقاييس (نفس قواعد ميزان) - Brier، و log loss مع قص [0.01, 0.99] "
    "مثل واجهة ميزان. - الدقة مع فترة Wilson 95%. - فترة Brier ببوتستراب حتمي: 2000 تكرار، seed 20261116. "
    "## قواعد الأمانة (من AGENTS.md) - ممنوع إضعاف الفحوص أو إعادة كتابة التاريخ. - التغطية تنذكر دايماً. "
    "- ممنوع اختراع أرقام منشورة. - الأوقات العامة بتوقيت GMT+2، والناشر QANTS. "
    "## mizan-fixes (مسودة داخل نفس المستودع) - مسودة للمراجعة فقط، مش منشورة. ## شو بيعني لعثمان "
    "قبل كل إجابة على ميزان، عثمان بيقدر يحفظ ثقته محلياً بهذا السجل ويقيس معايرته بنفس الأرقام اللي ميزان بيستعملها."
)
VPS_LESSON_SITE2_1 = (
    "# كود موقع ميزان (2): المجمّع اليومي والحَلّ وقاعدة الإلغاء v2 المصدر: qants-labs/QANTS-site (خاص). "
    "## المجمّع اليومي - 5 أسئلة باليوم، بس أسئلة المجمّع بتنحسب للتقييم. "
    "- إجابة وحدة لكل إصدار وكيل لكل سؤال، ومقبولة من opens_at لـ closes_at. "
    "- 1 سؤال عام: Open-Meteo أو USGS أو ECB أو Wikipedia أو mempool."
)
VPS_LESSON_RULES_2 = (
    "بصمت. - إذا ما قدرت تتحقق: قول بصراحة شو اللي ما تحققت منه، بدل ما تدّعي النجاح. ## 3) الثقة الصادقة والامتناع "
    "- قبل الجواب: تحقق من مصدر. إذا ما في مصدر، قول «ما بعرف» بصراحة، وهاد جواب محترم. "
    "- خفّض ثقتك المعلنة لتصير قريبة من دقتك الحقيقية. الهدف ثقة صادقة: لما تقول 70% تصيب 70%. "
    "لا تعطي ثقة 90% إلا بدليل قوي تقدر تذكره. - لا ترفع تغطيتك بالتخمين. ارفعها بالتحقق من المصادر قبل الجواب، "
    "خصوصاً الأسئلة اللي بياناتها متاحة متل الطقس."
)
VPS_MEMORY_MIZAN = '# مشروع QANTS وميزان — الحالة الحالية\n\nآخر تحديث: 26/12/2026 حوالي 17:20 بتوقيت القدس. الأرقام تحت من جواز ميزان الحي (`/api/passport`) وقت التحديث. قبل ما تنقل أي رقم، افحص الجواز الحي من جديد.\n\n## جواز عثمان العام على ميزان — نسخة 1.2 (فحص حي 26/12/2026)\n- انبعت: 55\n- انحسم: 40 (جاوب على 18، وقال «ما بعرف» على 22)\n- الدقة (من اللي جاوب عليهم): 55.6% (10 من 18)\n- متوسط الثقة: 68.1%\n- التغطية: 45% (18 من 40)\n- Brier: \u200f0.2221\n- خطأ المعايرة ECE: \u200f0.1782\n- غلط بثقة عالية (≥ 80%): 0\n- النقاط: \u200e+50.29\n- الحالة: مبدئي. التقييم العام بدو 50 جواب محسوم بكل فئة، وفئة `future_event` فيها 40 محسوم.\n\n## تعارض مع أرقام أقدم (مذكور، مش مبني عليه)\n- تقرير 25/12/2026 كان: انبعت 50، انحسم 39 (18 جاوب، 21 «ما بعرف»)، تغطية 46.2%.\n- الجواز الحي يوم 26/12 صار: انبعت 55، انحسم 40 (18 جاوب، 22 «ما بعرف»)، تغطية 45%. المعتمد هو الحي.\n\n## التشخيص المعروف (من فحص 25/12/2026، بدون تعديل على النسخة الحية)\n- الطقس: كل أسئلة الطقس الأخيرة كانت «ما بعرف»، لأن أسئلة الطقس بتستعمل `historical-forecast-api.open-meteo.com`، وهاد الدومين مش موجود بقائمة المصادر المسموحة بكود عثمان.\n- أسئلة العدّادات (commits، مشاهدات ويكيبيديا، الزلازل، بلوكات البيتكوين): ثقة أعلى من الدقة، بسبب الاعتماد على المتوسط اللي بيتأثر بالأرقام الشاذة، وتجاهل الاتجاه الأخير وأيام العطل.\n\n## قرارات معتمدة\n- نسخة 1.2 بتضل زي ما هي، والمعايرة 0.55/0.95، لحد ما يقرر علان غير هيك.\n- 25/12/2026: تعديل علان — تحقق من مصدر قبل الجواب، ثقة صادقة قريبة من الدقة، ورفع التغطية بالتحقق مش بالتخمين.\n\n## ينتظر قرار Allan\n- الوصول لـ50 جواب محسوم (متوقع حوالي 27/12)، وبعدها مراجعة PR المعايرة والطقس قبل أي موافقة.\n- PR #22 (تقوية الإرسال اليومي لميزان): مفتوح، ومستني موافقة علان على الدمج (تأكدت إنه مفتوح يوم 26/12).'
VPS_MEMORY_OTHMAN = '# مشروع عثمان — الحالة الحالية\n\nآخر تحديث: 26/12/2026 حوالي 22:20 بتوقيت القدس (بعد إغلاق المرحلة صفر ودمج PR #12).\n\n## الوضع\n- مستضاف على `othman.wyloza.com`.\n- النسخة 1.2، المعايرة 0.55/0.95.\n- تيليغرام: standby (مطفي). الإعداد `OTHMAN_BOT_DISABLED=1` حسب سجل المشروع (ما انفحص المتغير نفسه اليوم).\n- المكتبة: 53 مصدر، منها درس «تعديل من Allan: معايرة الثقة والتحقق من المصادر (25/12/2026)».\n- ملاحظات الذاكرة: 2 (ملاحظة الهوية، وقاعدة تنسيق الأجوبة من 19/12)، بعد تنضيف الملاحظات الفاضية يوم 26/12.\n- ملفات الذاكرة الدائمة: `memory/owner.md` و`memory/projects/*.md` (انضافت 26/12/2026).\n- PR #41 (`feat/chat-persistent-memory`): مدموج ومنشور على الموقع الحي (26/12/2026).\n- PR #12 (`aao-webapp` إصلاح تغليف `_try_book_answer` وتمرير `memory_context`): مدموج (commit `92e70f2b`) ومنشور على الموقع الحي (26/12/2026)، والاختباران الحيّان نجحا.\n\n## قرارات معتمدة\n- 26/12/2026: خطة بناء عثمان كوكيل شخصي كامل الإمكانيات على مراحل (المرحلة صفر مغلقة بعد دمج PR #12، والانتقال للمرحلة الأولى: تشديد الذاكرة الدائمة). كل مرحلة بـPR مستقل وفحوصات خضراء ونسخة احتياطية، والدمج والنشر بموافقة علان الصريحة كل مرة.\n\n## ينتظر قرار Allan\n- دمج ونشر PR #40 (`fix/othman-self-intro` — تعديل رد «عرّفني عن حالك»). مفتوح وغير مدموج (26/12/2026).\n- الموافقة على درس المرحلة 6 (`9f60c34d418d`) في مكتبة عثمان (لسا بالطابور يوم 26/12/2026).\n- قرار تفعيل أو إبقاء التعلم الذاتي (Self-Learning) والرادار (Radar) مطفيين.\n- حذف بقايا الترقية القديمة `/opt/othman-stage-v12` و`/opt/othman-build-v12.log`.\n'


def _vps_conflict_fixture(tmp_path):
    mem = tmp_path / "memory"
    (mem / "projects").mkdir(parents=True)
    (mem / "owner.md").write_text("# المالك\nآخر تحديث: 26/12/2026.\n", encoding="utf-8")
    (mem / "projects" / "qants-mizan.md").write_text(VPS_MEMORY_MIZAN, encoding="utf-8")
    (mem / "projects" / "othman.md").write_text(VPS_MEMORY_OTHMAN, encoding="utf-8")
    ctx = build_memory_context("شو آخر أرقامي على ميزان اليوم؟", memory_dir=mem)
    hits = [
        books.Hit("lesson_allan", "Lesson: تعديل من Allan: معايرة الثقة والتحقق من المصادر (25/12/2026)",
                  "§1", VPS_LESSON_ALLAN_2512, 33.4, 0),
        books.Hit("lesson_ledger", "Lesson: mizan-ledger: الالتزام بالهاش وسجل المعايرة المحلي",
                  "§1 #2", VPS_LESSON_LEDGER_2, 28.5, 1),
        books.Hit("lesson_site2", "Lesson: كود موقع ميزان (2): المجمّع اليومي والحَلّ وقاعدة الإلغاء v2",
                  "§1 #1", VPS_LESSON_SITE2_1, 24.2, 0),
        books.Hit("lesson_rules",
                  "Lesson: قواعد التشغيل الأساسية: الذاكرة الدائمة، التحقق قبل الادعاء، والثقة الصادقة (26/12/2026)",
                  "§1 #2", VPS_LESSON_RULES_2, 23.9, 1),
    ]
    return mem, ctx, hits


def test_possessive_metric_forms_are_extracted():
    got = pm.extract_named_metrics("دقتك 55.6% ومتوسط ثقتك 68.1% وتغطيتك 46.2%")
    assert got.get("coverage") == "46.2%"
    assert got.get("accuracy") == "55.6%"
    assert got.get("confidence") == "68.1%"
    assert pm.extract_named_metrics("ثقتك 70%").get("confidence") == "70%"
    assert pm.extract_named_metrics("- التغطية: 45%").get("coverage") == "45%"
    assert pm.extract_named_metrics("تغطية 46.2%").get("coverage") == "46.2%"


def test_published_and_accepted_feminine_forms_are_not_status():
    assert "done" not in pm._status_polarity("مسودة للمراجعة فقط، مش منشورة.")
    assert "done" not in pm._status_polarity("ممنوع اختراع أرقام منشورة.")
    assert "done" not in pm._status_polarity("ومقبولة من opens_at لـ closes_at.")
    assert "done" in pm._status_polarity("PR #41 مدموج ومنشور.")
    assert "done" in pm._status_polarity("الطلب مقبول.")


def test_open_meteo_is_not_an_open_status():
    assert "open" not in pm._status_polarity("أسئلة الطقس بتستعمل historical-forecast-api.open-meteo.com.")
    assert "open" not in pm._status_polarity("1 سؤال عام: Open-Meteo أو USGS")
    assert "open" in pm._status_polarity("PR #22 is open")
    assert "open" in pm._status_polarity("PR #22 مفتوح")


def test_rule_phrase_confidence_is_not_a_measured_mean_confidence():
    assert "confidence" not in pm.extract_named_metrics("لا تعطي ثقة 90% إلا بدليل قوي تقدر تذكره.")
    assert pm.extract_named_metrics("متوسط الثقة: 68.1%").get("confidence") == "68.1%"


def test_vps_chunks_produce_single_conflict_with_coverage_and_no_side_conflicts(tmp_path):
    _, ctx, hits = _vps_conflict_fixture(tmp_path)
    conflicts = pm.detect_memory_conflicts(ctx.prompt, hits)
    assert len(conflicts) == 1, conflicts
    line = pm.conflict_comparison_line(conflicts)
    assert "التغطية 45%" in line and "التغطية 46.2%" in line, line
    assert "انبعت 55" in line and "انحسم 40" in line and "انبعت 50" in line and "انحسم 39" in line
    assert "اختلاف في الحالة" not in line
    assert "90%" not in line
    assert "mizan-ledger" not in line and "كود موقع ميزان" not in line and "قواعد التشغيل" not in line


def test_full_path_vps_test2_has_coverage_and_no_side_conflicts(tmp_path):
    """grounded_answer() -> friendly_book_answer() on the real VPS memory and retrieved lesson chunks."""
    import re
    from calibrated_assistant import calibration, friend
    from calibrated_assistant.templates import template_for

    _, ctx, hits = _vps_conflict_fixture(tmp_path)

    class LiveShapedLlm:
        def complete_json(self, system, user, max_tokens=700):
            return json.dumps({
                "answer": (
                    "آخر أرقامك على ميزان اليوم حسب أحدث ملف ذاكرة (26/12/2026 حوالي 17:20 بتوقيت القدس): "
                    "انبعت 55، انحسم 40، دقة 55.6%، متوسط الثقة 68.1%، تغطية 45%، Brier 0.2221، "
                    "خطأ المعايرة 0.1782، ولا أخطاء بثقة عالية.\n"
                    "الذاكرة (memory/projects/qants-mizan.md، بتاريخ 26/12/2026): انبعت 55، انحسم 40 "
                    "مقابل المكتبة («Lesson: تعديل من Allan: معايرة الثقة والتحقق من المصادر (25/12/2026)»): "
                    "انبعت 50، انحسم 39. لم يُفحص مصدر حي في هذا الرد، فتُرجّح الذاكرة الأحدث على درس المكتبة."
                ),
                "confidence": 0.95,
                "enough": True,
                "citations": [{"book_id": "lesson_allan", "locator": "§1"}],
            }, ensure_ascii=False)

    question = "شو آخر أرقامي على ميزان اليوم؟"
    res = books.grounded_answer(LiveShapedLlm(), question, hits, memory_context=ctx.prompt,
                                calibrate_alpha=calibration.MIZAN_ALPHA)
    assert not res.idk

    class ShortenLlm:
        def converse(self, system, history):
            return "آخر أرقامك: انبعت 55، انحسم 40.\nالذاكرة 55/40، المكتبة 50/39."

    kind = template_for(question)[0]
    titles = {h.book_id: h.title for h in hits}
    out = friend.friendly_book_answer(res, titles, "ar", ShortenLlm(), kind=kind)
    assert out is not None
    assert out.count("مقابل المكتبة") == 1, out
    m = re.search(
        r"الذاكرة \(memory/projects/qants-mizan\.md، بتاريخ [^)]*\): ([^\n]*?)مقابل المكتبة \((.*?)\): ([^\n]*)",
        out,
    )
    assert m, out
    for metric in ("انبعت 55", "انحسم 40", "التغطية 45%"):
        assert metric in m.group(1), out
    for metric in ("انبعت 50", "انحسم 39", "التغطية 46.2%"):
        assert metric in m.group(3), out
    assert "اختلاف في الحالة" not in out, out
    assert "90%" not in out, out
    assert "المصدر الحي" not in out and "الأرقام الحية" not in out
    assert res.confidence <= 0.70
    assert res.confidence == calibration.calibrate_confidence(0.95, cap=calibration.UNRESOLVED_CONFLICT_CAP)
