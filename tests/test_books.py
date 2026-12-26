import io
import json
import zipfile
from pathlib import Path

import pytest

from calibrated_assistant.books import (
    BookError, Library, chunk_pages, extract, format_book_answer, grounded_answer,
    normalize_ar, parse_book_answer, tokens,
)
from calibrated_assistant.telegram_bot import TelegramBot, TEXT
from test_telegram import OWNER, STRANGER, FakeApi, FakeLlm, make_bot, upd


def _pdf(text: str, pages=None) -> bytes:
    pages = pages if pages is not None else [text]
    content_objs = []
    kids = []
    # objects: 1 catalog, 2 pages, 3 font, then pairs of page+content
    next_id = 4
    page_ids = []
    streams = []
    for i, t in enumerate(pages):
        # simple Latin or leave as-is; for Arabic, use hex later if needed
        safe = t.encode("latin-1", "replace").decode("latin-1")
        stream = f"BT /F1 12 Tf 20 100 Td ({safe}) Tj ET".encode()
        streams.append(stream)
        page_ids.append(next_id)
        next_id += 2
    # We'll assemble more carefully below
    out = io.BytesIO()
    # Use a well-formed minimal PDF via report-less manual writer
    objs = []
    def add(body: bytes) -> int:
        objs.append(body)
        return len(objs)
    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    page_obj_ids = []
    content_ids = []
    for t in pages:
        safe = "".join(c if 32 <= ord(c) < 127 and c not in "()\\" else " " for c in t)
        stream = f"BT /F1 12 Tf 20 100 Td ({safe}) Tj ET".encode()
        cid = add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        content_ids.append(cid)
        page_obj_ids.append(None)
    # placeholder, fill after pages parent id known
    pages_id = len(objs) + 1  # will be added after pages... actually we need pages object after page objects
    # create page objects pointing to a pages parent we'll insert last-1
    parent_id_placeholder = 0
    real_page_ids = []
    tmp_pages = []
    for cid in content_ids:
        # we'll rewrite; for now store
        tmp_pages.append(cid)
    # We'll rebuild simply:
    objs = []
    def add(body: bytes) -> int:
        objs.append(body)
        return len(objs)
    font = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    content_ids, texts_ok = [], []
    for t in pages:
        safe = "".join(c if 32 <= ord(c) < 127 and c not in "()\\" else " " for c in t)
        stream = f"BT /F1 12 Tf 20 100 Td ({safe}) Tj ET".encode()
        content_ids.append(add(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"))
    # page objects come next, parent will be after them
    page_start = len(objs) + 1
    parent_id = page_start + len(content_ids)
    page_ids = []
    for cid in content_ids:
        pid = add(b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 300 200] /Contents %d 0 R /Resources << /Font << /F1 1 0 R >> >> >>" % (parent_id, cid))
        page_ids.append(pid)
    kids = " ".join(f"{i} 0 R" for i in page_ids)
    add(b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids.encode(), len(page_ids)))
    add(b"<< /Type /Catalog /Pages %d 0 R >>" % parent_id)
    catalog_id = len(objs)
    # xref
    buf = b"%PDF-1.1\n"
    offsets = [0]
    for i, body in enumerate(objs, 1):
        offsets.append(len(buf))
        buf += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(buf)
    buf += f"xref\n0 {len(objs)+1}\n".encode()
    buf += b"0000000000 65535 f \n"
    for off in offsets[1:]:
        buf += f"{off:010d} 00000 n \n".encode()
    buf += f"trailer << /Size {len(objs)+1} /Root {catalog_id} 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return buf


def _epub(title: str, body: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml",
                   '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        z.writestr("OEBPS/content.opf",
                   '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" unique-identifier="id" version="2.0">'
                   f'<metadata><dc:title xmlns:dc="http://purl.org/dc/elements/1.1/">{title}</dc:title></metadata>'
                   '<manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
                   '<spine><itemref idref="c1"/></spine></package>')
        z.writestr("OEBPS/ch1.xhtml",
                   f'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>{title}</title></head>'
                   f'<body><h1>{title}</h1><p>{body}</p></body></html>')
    return buf.getvalue()


def lib(tmp_path) -> Library:
    return Library(tmp_path / "books")


# ---------- extract / normalize / chunk

def test_normalize_arabic_strips_tashkeel_and_alef_variants():
    assert normalize_ar("اَلْكِتَابُ") == "الكتاب"
    assert normalize_ar("أحمد") == normalize_ar("احمد")
    assert "الكتاب" in tokens("هذا هو اَلْكِتَابُ")


def test_extract_txt_md_pdf_epub(tmp_path):
    p = tmp_path / "a.txt"
    p.write_text("Hello world. " * 20, encoding="utf-8")
    pages, kind = extract(p, "a.txt")
    assert kind == "txt" and "Hello world" in pages[0][1]
    (tmp_path / "n.md").write_text("# Title\n\nSome markdown.", encoding="utf-8")
    pages, kind = extract(tmp_path / "n.md", "n.md")
    assert kind == "md" and "markdown" in pages[0][1]
    pdf = tmp_path / "p.pdf"
    pdf.write_bytes(_pdf("The secret token of the oak is acorn-42."))
    pages, kind = extract(pdf, "p.pdf")
    assert kind == "pdf" and any("acorn-42" in t for _, t in pages)
    ep = tmp_path / "e.epub"
    ep.write_bytes(_epub("Oak Lore", "The secret token of the oak is acorn-42."))
    pages, kind = extract(ep, "e.epub")
    assert kind == "epub" and any("acorn-42" in t for _, t in pages)


def test_scanned_pdf_and_unsupported_and_empty(tmp_path):
    empty_pdf = tmp_path / "blank.pdf"
    empty_pdf.write_bytes(_pdf("   "))  # only spaces -> no extractable words, may still have spaces
    # a PDF with literally no text operators:
    empty_pdf.write_bytes(_pdf(""))
    with pytest.raises(BookError) as e:
        # empty stream might still be one blank page; force no text
        extract(empty_pdf, "blank.pdf")
    assert str(e.value) in {"scanned_pdf", "empty"}
    with pytest.raises(BookError) as e:
        extract(tmp_path / "x.doc" if False else empty_pdf, "notes.docx")
    assert str(e.value) == "unsupported_type"
    z = tmp_path / "z.txt"
    z.write_text("   \n")
    with pytest.raises(BookError):
        extract(z, "z.txt")


def test_chunking_keeps_page_labels_and_overlaps():
    pages = [("p.1", "A" * 2000), ("p.2", "short")]
    chunks = chunk_pages(pages, size=500, overlap=50)
    assert chunks[0][0].startswith("p.1") and chunks[-1][0].startswith("p.2")
    assert all(len(t) <= 500 for _, t in chunks)
    assert len(chunks) > 2


# ---------- library

def test_library_add_search_delete_and_limits(tmp_path):
    L = lib(tmp_path)
    f = tmp_path / "oak.txt"
    f.write_text("The secret token of the oak is acorn-42. Oaks grow from acorns.\n" * 8)
    meta = L.add(f, "oak lore.txt", title="Oak Lore")
    assert meta.chunks >= 1 and (tmp_path / "books" / f"{meta.id}.bin").exists()
    assert oct((tmp_path / "books").stat().st_mode)[-3:] == "700"
    hits = L.search("What is the secret token of the oak?")
    assert hits and "acorn-42" in hits[0].text and hits[0].title == "Oak Lore"
    # Arabic query against Arabic text (with tashkeel in the book)
    g = tmp_path / "ar.txt"
    g.write_text("اَلْكِتَابُ يَقُول إن عاصمة فلسطين هي القدس.")
    L.add(g, "ar.txt", title="كتاب الجغرافيا")
    hits = L.search("شو عاصمة فلسطين حسب الكتاب؟")
    assert hits and "القدس" in hits[0].text
    L.delete(meta.id)
    assert L.get(meta.id) is None
    with pytest.raises(BookError) as e:
        L.delete("no-such")
    assert str(e.value) == "unknown_book"


def test_duplicate_and_too_large(tmp_path):
    L = lib(tmp_path)
    f = tmp_path / "a.txt"
    f.write_text("same body for the book about rivers and mountains.")
    L.add(f, "a.txt")
    with pytest.raises(BookError) as e:
        L.add(f, "a-copy.txt")
    assert str(e.value) == "duplicate"
    big = tmp_path / "big.txt"
    big.write_bytes(b"x" * 100)
    with pytest.raises(BookError) as e:
        L.add(big, "big.txt", max_bytes=50)
    assert str(e.value) == "too_large"


# ---------- grounded answering

class BookLlm:
    is_stub = False
    name = "book-llm"

    def __init__(self, payload):
        self.payload, self.seen = payload, []

    def complete_json(self, system, user, **kw):
        self.seen.append(user)
        return json.dumps(self.payload) if not isinstance(self.payload, str) else self.payload

    def converse(self, *a, **k):
        raise AssertionError("book answers must not use free-form converse")

    def answer(self, *a, **k):
        raise AssertionError("book answers must not use the yes/no graph")


def test_grounded_answer_cites_and_respects_threshold_and_never_invents_citations(tmp_path):
    L = lib(tmp_path)
    f = tmp_path / "oak.txt"
    f.write_text("The secret token of the oak is acorn-42.")
    L.add(f, "oak.txt", title="Oak Lore")
    hits = L.search("secret token of the oak")
    model = BookLlm({"answer": "It is acorn-42.", "confidence": 0.9, "enough": True,
                     "citations": [{"book_id": hits[0].book_id, "locator": hits[0].locator},
                                   {"book_id": "invented", "locator": "p.99"}]})
    r = grounded_answer(model, "What is the secret token?", hits, threshold=0.55, cap=0.95, lang="en")
    assert not r.idk and r.confidence == 0.9 and "acorn-42" in r.answer
    assert all(c["book_id"] != "invented" for c in r.citations)
    assert "Oak Lore" in format_book_answer("en", r, {hits[0].book_id: "Oak Lore"})
    # below threshold / not enough -> IDK
    model.payload = {"answer": "maybe acorn-42", "confidence": 0.52, "enough": True, "citations": []}
    r = grounded_answer(model, "What is the secret token?", hits, threshold=0.55, cap=0.95, lang="ar")
    assert r.idk and r.answer == "ما بعرف"
    model.payload = {"answer": "I guess it's gold.", "confidence": 0.99, "enough": False, "citations": []}
    r = grounded_answer(model, "What is the secret token?", hits, lang="en")
    assert r.idk and "I don't know" in r.answer
    # empty hits
    r = grounded_answer(model, "???", [], lang="ar")
    assert r.idk
    # cap
    model.payload = {"answer": "It is acorn-42.", "confidence": 0.99, "enough": True,
                     "citations": [{"book_id": hits[0].book_id, "locator": hits[0].locator}]}
    r = grounded_answer(model, "What is the secret token?", hits, cap=0.95, lang="en")
    assert r.confidence == 0.95
    # parse failures -> IDK
    model.payload = "not json"
    assert grounded_answer(model, "q", hits, lang="en").idk


# ---------- Telegram wiring

def doc_upd(i, user, *, name="oak.txt", size=12, file_id="fid-1", caption="", chat_id=None):
    return {"update_id": i, "message": {
        "message_id": i, "from": user, "chat": {"id": chat_id or user["id"], "type": "private"},
        "caption": caption, "document": {"file_id": file_id, "file_name": name, "file_size": size, "mime_type": "text/plain"},
    }}


class FileApi(FakeApi):
    def __init__(self, files=None, **kw):
        super().__init__(**kw)
        self.files = files or {}          # file_id -> (path, bytes)
        self.downloaded = []

    def get_file(self, file_id):
        path, data = self.files[file_id]
        return {"file_id": file_id, "file_path": path, "file_size": len(data)}

    def download_file(self, file_path, dest, *, max_bytes):
        self.downloaded.append(file_path)
        data = next(d for p, d in self.files.values() if p == file_path)
        if len(data) > max_bytes:
            raise Exception("too big")
        dest.write_bytes(data)
        return len(data)


def _bot(tmp_path, *, model=None, api=None, library=None):
    bot, _api, model = make_bot(tmp_path, model=model or BookLlm({"answer": "x", "confidence": 0.9, "enough": True, "citations": []}))
    L = library or lib(tmp_path)
    bot.library = L
    if api:
        bot.api = api
    return bot, bot.api, L


def test_owner_can_upload_list_ask_and_delete_a_book(tmp_path):
    body = b"The secret token of the oak is acorn-42. Oaks grow from acorns.\n" * 6
    api = FileApi(files={"fid-1": ("docs/oak.txt", body)})
    model = BookLlm({"answer": "The token is acorn-42.", "confidence": 0.88, "enough": True,
                     "citations": []})
    bot, _, L = _bot(tmp_path, model=model, api=api)
    bot.handle_update(doc_upd(1, OWNER, name="oak.txt", size=len(body), caption="Oak Lore"))
    out = api.texts()[-1]
    assert "Oak Lore" in out and "خزّنت" in out
    book_id = L.list()[0].id
    # fill citation now that we know ids
    hits = L.search("secret token")
    model.payload["citations"] = [{"book_id": hits[0].book_id, "locator": hits[0].locator}]
    bot.handle_update(upd(2, OWNER, "/books"))
    assert book_id in api.texts()[-1] and "Oak Lore" in api.texts()[-1]
    bot.handle_update(upd(3, OWNER, "/book What is the secret token of the oak?"))
    ans = api.texts()[-1]
    # Mizan calibrator α = 0.672: 0.5 + 0.672 * (0.88 - 0.5) = 0.7554 -> 76%
    assert "acorn-42" in ans and "Oak Lore" in ans and "76%" in ans
    # automatic mode (not a claim, distinctive terms)
    bot.handle_update(upd(4, OWNER, "What is the secret token of the oak?"))
    assert "acorn-42" in api.texts()[-1]
    bot.handle_update(upd(5, OWNER, f"/book_delete {book_id}"))
    assert "حذفت" in api.texts()[-1] or "Deleted" in api.texts()[-1]
    bot.handle_update(upd(6, OWNER, "/books"))
    assert "ما عندي كتب" in api.texts()[-1] or "no books stored" in api.texts()[-1]


def test_stranger_cannot_upload_or_list_books(tmp_path):
    api = FileApi(files={"fid-1": ("docs/oak.txt", b"hello book")})
    bot, _, L = _bot(tmp_path, api=api)
    bot.handle_update(doc_upd(1, STRANGER, name="oak.txt", size=10))
    bot.handle_update(upd(2, STRANGER, "/books"))
    assert L.list() == []
    assert all("خاص" in t or "private" in t for t in api.texts())


def test_too_large_is_refused_before_download(tmp_path):
    api = FileApi(files={"fid-1": ("docs/oak.txt", b"x")})
    bot, _, _ = _bot(tmp_path, api=api)
    bot.handle_update(doc_upd(1, OWNER, size=21 * 1024 * 1024))
    assert api.downloaded == []
    assert "20 ميغا" in api.texts()[-1]


def test_help_lists_book_commands_and_existing_commands_still_work(tmp_path):
    bot, api, _ = _bot(tmp_path)
    bot.handle_update(upd(1, OWNER, "/commands"))
    h = api.texts()[-1]
    assert "/books" in h and "/book_delete" in h and "/pool" in h and "ما بعرف" in h      # the old full list is still there
    bot.handle_update(upd(1, OWNER, "/help"))
    assert api.markups[-1]["keyboard"][0][0]["text"] == "💬 احكي" and len(api.texts()[-1]) < 300   # /help is the short menu
    bot.handle_update(upd(2, OWNER, "/book"))
    assert "وبعديه السؤال" in api.texts()[-1]
