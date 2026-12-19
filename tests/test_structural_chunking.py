"""Fix 4: chunk at headings and between list items, with overlap; a list is never cut inside an item,
and a list that fits in one chunk is never split across two."""
from __future__ import annotations

from calibrated_assistant.books import chunk_pages
from calibrated_assistant.chunking import is_structured, structural_chunks

REASONS = [f"{i}. سبب رقم {i}: " + "شرح السبب بتفصيل " * 5 for i in range(1, 11)]
N = len(REASONS)
LESSON = ("# كود موقع ميزان (2)\n\n"
          "## مقدمة\n" + "هاد الدرس بيشرح كيف بيشتغل كود الموقع وكيف بنحسب النتيجة. " * 6 + "\n\n"
          "## أسباب VOID\n"
          "الجواب بيصير VOID بهالحالات:\n" + "\n".join(REASONS) + "\n\n"
          "## ملاحظات\n" + "ملاحظة أخيرة عن الكود. " * 5)


def test_detects_structure_only_when_present():
    assert is_structured(LESSON)
    assert not is_structured("plain prose. " * 50)
    assert is_structured("- one\n- two\n")


def test_reasons_list_stays_in_one_chunk_with_its_heading():
    chunks = structural_chunks(LESSON, size=1200, overlap=200)
    holding = [c for c in chunks if "سبب رقم 1" in c]
    assert len(holding) == 1
    c = holding[0]
    assert c.startswith("## أسباب VOID")
    assert all(f"سبب رقم {i}:" in c for i in range(1, N + 1))     # the whole list, not half of it


def test_every_chunk_is_within_size_and_headings_are_boundaries():
    chunks = structural_chunks(LESSON, size=1200, overlap=200)
    assert all(len(c) <= 1200 for c in chunks)
    assert not any("## مقدمة" in c and "## أسباب VOID" in c for c in chunks)


def test_long_list_splits_between_items_with_overlap():
    items = [(f"- item {i}: " + "word " * 30).strip() for i in range(12)]
    text = "## Big list\n" + "\n".join(items)
    chunks = structural_chunks(text, size=500, overlap=200)
    assert len(chunks) > 1
    for c in chunks:
        assert c.startswith("## Big list")
        for line in c.split("\n")[1:]:
            assert line in items                                  # never a broken item
    # overlap: each next chunk repeats the last item of the previous one
    for a, b in zip(chunks, chunks[1:]):
        assert a.split("\n")[-1] == b.split("\n")[1]


def test_chunk_pages_uses_structure_and_keeps_old_path_for_prose():
    out = chunk_pages([("§1", LESSON)], size=1200, overlap=200)
    assert all(loc.startswith("§1 #") for loc, _ in out) and len({loc for loc, _ in out}) == len(out)
    prose = chunk_pages([("p.1", "A" * 2000)], size=500, overlap=50)
    assert all(len(t) <= 500 for _, t in prose) and len(prose) > 2


def test_library_answers_see_the_whole_list(tmp_path):
    from tests.test_books import lib
    L = lib(tmp_path)
    f = tmp_path / "lesson.md"
    f.write_text(LESSON)
    L.add(f, "lesson.md", title="Lesson: كود موقع ميزان (2)")
    top = L.search("أسباب VOID", k=1)[0]
    assert all(f"سبب رقم {i}:" in top.text for i in range(1, N + 1))


def test_rechunk_recuts_an_old_source_from_its_stored_file(tmp_path, monkeypatch):
    from calibrated_assistant import books
    from tests.test_books import lib
    L = lib(tmp_path)
    f = tmp_path / "lesson.md"
    f.write_text(LESSON)
    real = books.chunk_pages          # simulate a source cut by the old fixed-size chunker (half the list lost)
    monkeypatch.setattr(books, "chunk_pages", lambda pages, **kw: [("§1", " ".join(pages[0][1].split())[:700])])
    meta = L.add(f, "lesson.md", title="Lesson: كود موقع ميزان (2)")
    monkeypatch.setattr(books, "chunk_pages", real)
    assert not all(f"سبب رقم {i}:" in L.search("أسباب VOID", k=1)[0].text for i in range(1, N + 1))
    done = L.rechunk()
    assert done[meta.id] >= 2 and L.get(meta.id).chunks == done[meta.id]
    top = L.search("أسباب VOID", k=1)[0]
    assert all(f"سبب رقم {i}:" in top.text for i in range(1, N + 1))
