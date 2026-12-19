"""Markdown lessons are chunked at their headings, so a list under one heading stays in one chunk."""
from __future__ import annotations

from calibrated_assistant.books import markdown_sections
from tests.test_books import lib

DOC = (
    "# كود موقع ميزان (2)\n\n"
    "## المجمّع اليومي\n" + ("- 5 أسئلة باليوم.\n" * 60) +
    "## قاعدة الإلغاء\n- السبب 1: المصدر ما أعطى قيمة خلال 72 ساعة.\n- السبب 2: ب.\n- السبب 3: ج.\n"
)


def test_sections_follow_headings():
    secs = markdown_sections(DOC)
    void = [t for _, t in secs if "قاعدة الإلغاء" in t]
    assert len(void) == 1
    assert all(f"السبب {i}" in void[0] for i in (1, 2, 3))
    assert void[0].startswith("[كود موقع ميزان (2)]")


def test_plain_text_stays_one_section():
    assert markdown_sections("no headings here at all") == [("§1", "no headings here at all")]


def test_rechunk_keeps_list_together(tmp_path):
    L = lib(tmp_path)
    meta = L.add_text("Lesson: ميزان 2", DOC, filename="m2.md")
    assert L.rechunk(meta.id) >= 2
    chunks = [t for _, t in L.chunks_of(meta.id)]
    assert any(all(f"السبب {i}" in t for i in (1, 2, 3)) for t in chunks)
