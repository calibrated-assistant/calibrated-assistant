"""PDF text extraction without system tools, duplicate text across formats, and source provenance."""
import json
import sqlite3
from pathlib import Path

import pytest

from calibrated_assistant import books
from calibrated_assistant.books import (
    BookError, DuplicateText, Hit, Library, basis_cap, extract, grounded_answer,
)
from tests.test_mcp_server import call
from tests.test_mcp_writes import GroundedFake, _wired

ARXIV = Path("/workspace/othman-pdf-test")


def make_pdf(path: Path, lines: list[str] | None) -> Path:
    """A minimal one-page PDF; lines=None makes a page with no text layer (like a scan)."""
    if lines:
        ops = ["BT", "/F1 11 Tf", "72 760 Td", "14 TL"]
        for ln in lines:
            ops.append("(" + ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ") Tj T*")
        ops.append("ET")
        stream = "\n".join(ops).encode("latin-1")
    else:
        stream = b"0 0 1 rg 72 72 200 200 re f"
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(bytes(out))
    return path


PAPER = [f"Line {i}: agents call tools through a protocol, keep memory, and plan over long tasks number {i}."
         for i in range(40)]


@pytest.fixture
def no_poppler(monkeypatch):
    """Simulate Windows: no pdftotext anywhere."""
    monkeypatch.setattr(books, "_which", lambda name: None)


def test_text_pdf_extracts_with_no_system_tools(tmp_path, no_poppler):
    pages, kind = extract(make_pdf(tmp_path / "paper.pdf", PAPER))
    assert kind == "pdf" and pages[0][0] == "p.1" and "agents call tools" in pages[0][1]


def test_scan_is_reported_as_scan_and_missing_reader_is_not(tmp_path, no_poppler, monkeypatch):
    with pytest.raises(BookError, match="scanned_pdf"):
        extract(make_pdf(tmp_path / "scan.pdf", None))
    monkeypatch.setattr(books, "_pdf_pypdf", lambda p: None)   # broken install: no reader at all
    with pytest.raises(BookError, match="no_pdf_reader"):
        extract(make_pdf(tmp_path / "paper.pdf", PAPER))


@pytest.mark.skipif(not ARXIV.exists(), reason="real arXiv PDFs are only on the dev box")
def test_real_arxiv_pdfs_extract_without_poppler(no_poppler):
    for f in sorted(ARXIV.glob("*.pdf")):
        pages, kind = extract(f)
        assert kind == "pdf" and len(pages) > 20 and sum(len(t) for _, t in pages) > 50000, f.name
        assert f.stem in pages[0][1] or "arXiv" in " ".join(t for _, t in pages[:2]) or len(pages) > 20


def test_same_text_as_pdf_and_txt_is_a_duplicate(tmp_path, no_poppler):
    lib = Library(tmp_path / "books")
    pdf = lib.add(make_pdf(tmp_path / "paper.pdf", PAPER), "paper.pdf", added_by="claude")
    # the .txt twin: same words, different line breaks and spacing
    twin = tmp_path / "paper.txt"
    twin.write_text("\n\n".join(" ".join(PAPER[i:i + 3]) for i in range(0, len(PAPER), 3)), encoding="utf-8")
    with pytest.raises(DuplicateText) as e:
        lib.add(twin, "paper.txt")
    assert e.value.existing.id == pdf.id and len(lib.list()) == 1
    other = tmp_path / "other.txt"
    other.write_text(" ".join(f"Sentence {i} about weekly SPY options, premiums, theta decay and risk."
                              for i in range(60)), encoding="utf-8")
    lib.add(other, "other.txt")                                    # related topic, different text: accepted
    assert len(lib.list()) == 2


@pytest.mark.skipif(not ARXIV.exists() or books._which("pdftotext") is None, reason="needs the dev box")
def test_real_pdf_and_an_independently_extracted_txt_are_duplicates(tmp_path):
    import subprocess
    src = ARXIV / "2210.03629.pdf"
    txt = tmp_path / "react.txt"
    subprocess.run(["pdftotext", str(src), str(txt)], check=True)   # a different extractor than pypdf
    lib = Library(tmp_path / "books")
    lib.add(txt, "react.txt")
    with pytest.raises(DuplicateText):
        lib.add(src, src.name)


def test_old_library_is_migrated_without_data_loss(tmp_path):
    root = tmp_path / "books"
    root.mkdir()
    db = sqlite3.connect(root / "index.sqlite3")
    db.executescript("""
        CREATE TABLE books (id TEXT PRIMARY KEY, title TEXT, filename TEXT, kind TEXT, sha256 TEXT UNIQUE,
          bytes INTEGER, chars INTEGER, pages INTEGER, chunks INTEGER, added_at TEXT,
          origin TEXT NOT NULL DEFAULT 'local');
        CREATE TABLE chunks (book_id TEXT, ordinal INTEGER, locator TEXT, text TEXT, PRIMARY KEY (book_id, ordinal));
        INSERT INTO books VALUES ('react-1','ReAct','ReAct.txt','txt','a',10,40,1,1,'2026-12-04T20:00:00+00:00','claude');
        INSERT INTO books VALUES ('mine-2','My notes','note.md','md','b',10,40,1,1,'2026-12-04T20:00:00+00:00','claude');
        INSERT INTO books VALUES ('tg-3','Book','book.pdf','pdf','c',10,40,1,1,'2026-12-04T20:00:00+00:00','local');
        INSERT INTO chunks VALUES ('react-1',1,'§1','reasoning and acting interleaved in language models');
        INSERT INTO chunks VALUES ('mine-2',1,'§1','something composed inline about agents');
        INSERT INTO chunks VALUES ('tg-3',1,'p.1','a telegram book about markets');
    """)
    db.commit()
    db.close()
    lib = Library(root)
    got = {b.id: (b.added_by, b.source_kind, b.origin, b.title, b.chunks) for b in lib.list()}
    assert got == {"react-1": ("claude", "file", "claude", "ReAct", 1),
                   "mine-2": ("claude", "user_text", "claude", "My notes", 1),
                   "tg-3": ("local", "file", "local", "Book", 1)}
    assert lib.search("reasoning acting")[0].basis == "file"
    assert lib.search("composed inline")[0].basis == "user_text"
    Library(root)                                                  # migrating twice is a no-op


def test_only_file_and_url_count_as_evidence():
    assert basis_cap(["file", "url"]) == 0.95
    assert basis_cap(["file", "model_written"]) == 0.70
    assert basis_cap(["note"]) == 0.70 and basis_cap([]) == 0.70

    class M:
        def complete_json(self, system, user, max_tokens=700):
            return json.dumps({"answer": "Oakhaven", "confidence": 0.93, "enough": True,
                               "citations": [{"book_id": "b1", "locator": "§1"}]})
    real = [Hit("b1", "Gazetteer", "§1", "Oakhaven is the capital", 3.0, 1, "file")]
    written = [Hit("b1", "Gazetteer", "§1", "Oakhaven is the capital", 3.0, 1, "model_written")]
    assert grounded_answer(M(), "capital?", real, lang="en").confidence == 0.93
    assert grounded_answer(M(), "capital?", written, lang="en").confidence == 0.70


def test_mcp_records_who_added_and_what_kind_and_caps_model_written(tmp_path):
    model = GroundedFake()
    d, svc, _ = _wired(tmp_path, model=model)
    text = ("Arboria is a small highland kingdom. Its capital city is Oakhaven, founded in the year 412. "
            "The river Lynne runs through the market district of Oakhaven.")
    err, out, _ = call(d, "othman_add_source", {"title": "Claude's summary", "text": text})
    assert not err and out["added_by"] == "claude" and out["source_kind"] == "model_written"
    err, ans, _ = call(d, "othman_ask", {"statement": "What is the capital of Arboria?"})
    assert not err and ans["mode"] == "source" and ans["confidence"] == 0.70
    listed = call(d, "othman_list_sources")[1]["sources"][0]
    assert listed["source_kind"] == "model_written" and listed["counts_as_evidence"] is False
    # bad combinations are refused
    assert call(d, "othman_add_source", {"title": "x", "text": "y" * 30, "source_kind": "url"})[0]
    assert call(d, "othman_add_source", {"title": "x", "text": "y" * 30, "source_kind": "file"})[0]
    # a file in the sources folder is source_kind=file, and its twin is refused with the existing id
    src = svc.sources_root
    make_pdf(src / "paper.pdf", PAPER)
    err, f, _ = call(d, "othman_add_source", {"path": "paper.pdf"})
    assert not err and f["source_kind"] == "file" and f["added_by"] == "claude"
    assert call(d, "othman_add_source", {"path": "paper.pdf", "source_kind": "user_text"})[0]
    (src / "paper.txt").write_text("\n".join(PAPER), encoding="utf-8")
    err, msg, _ = call(d, "othman_add_source", {"path": "paper.txt"})
    assert err and f["id"] in json.dumps(msg) and "othman_remove_source" in json.dumps(msg)
