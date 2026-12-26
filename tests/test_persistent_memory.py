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
