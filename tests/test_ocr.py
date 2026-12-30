"""Local OCR for invoice photos and scanned PDFs (Tesseract ara+eng). The programs are faked here, so these tests run
without tesseract installed; one end-to-end test runs only where tesseract with Arabic + English is installed."""
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest

from calibrated_assistant.commerce import invoice, ocr, runner, tables

D = Decimal
TEXT = "\n".join(["ACME Supplies Ltd", "Invoice No: INV-2026-0042", "Date: 2026-12-20",
                  "Olive oil 1L 10 32.50 325.00", "Za'atar 500g 4 18.00 72.00", "Subtotal: 397.00",
                  "VAT 17%: 67.49", "Total: 464.49"])


class Done:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr


def fake_run(text=TEXT, langs="ara\neng\nosd", pages=1, fail=False):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if cmd[:2] == ["tesseract", "--list-langs"]:
            return Done(stderr="List of available languages in \"/usr/share/tessdata/\" (3):\n" + langs)
        if cmd[0] == "pdftoppm":
            for i in range(1, pages + 1):
                Path(f"{cmd[-1]}-{i:02d}.png").write_bytes(b"png")
            return Done()
        if cmd[0] == "tesseract":
            return Done(returncode=1) if fail else Done(stdout=text)
        raise AssertionError(cmd)
    run.calls = calls
    return run


def which_all(name):
    return f"/usr/bin/{name}"


def which_none(name):
    return None


def test_available_needs_both_arabic_and_english():
    assert ocr.available(which=which_all, run=fake_run(), env={})
    assert not ocr.available(which=which_all, run=fake_run(langs="eng\nosd"), env={})
    assert not ocr.available(which=which_none, run=fake_run(), env={})
    assert not ocr.available(which=which_all, run=fake_run(), env={"OTHMAN_OCR": "0"})


def test_photo_without_ocr_is_refused_as_before(tmp_path):
    p = tmp_path / "invoice.jpg"
    p.write_bytes(b"\xff\xd8\xff")
    with pytest.raises(tables.TableError, match="image_needs_ocr"):
        ocr.image_text(p, which=which_none, run=fake_run(), env={})


def test_photo_is_read_with_arabic_and_english(tmp_path):
    p = tmp_path / "invoice.png"
    p.write_bytes(b"png")
    run = fake_run()
    assert "INV-2026-0042" in ocr.image_text(p, which=which_all, run=run, env={})
    cmd = [c for c in run.calls if c[0] == "tesseract" and c[1] != "--list-langs"][0]
    assert cmd[cmd.index("-l") + 1] == "ara+eng"


def test_heic_and_empty_and_failed_reads_are_refused(tmp_path):
    h = tmp_path / "a.heic"
    h.write_bytes(b"x")
    with pytest.raises(tables.TableError, match="image_format_not_supported"):
        ocr.image_text(h, which=which_all, run=fake_run(), env={})
    p = tmp_path / "a.png"
    p.write_bytes(b"png")
    with pytest.raises(tables.TableError, match="ocr_no_text"):
        ocr.image_text(p, which=which_all, run=fake_run(text="  \n"), env={})
    with pytest.raises(tables.TableError, match="ocr_failed"):
        ocr.image_text(p, which=which_all, run=fake_run(fail=True), env={})


def test_scanned_pdf_pages_are_read_and_long_ones_are_cut(tmp_path, monkeypatch):
    p = tmp_path / "scan.pdf"
    p.write_bytes(b"%PDF-1.4")
    text, cut = ocr.scanned_pdf_text(p, which=which_all, run=fake_run(pages=2), env={})
    assert text.count("INV-2026-0042") == 2 and not cut
    monkeypatch.setattr(ocr, "MAX_PAGES", 2)
    text, cut = ocr.scanned_pdf_text(p, which=which_all, run=fake_run(pages=3), env={})
    assert text.count("INV-2026-0042") == 2 and cut


def test_scanned_pdf_without_pdftoppm_is_refused(tmp_path):
    p = tmp_path / "scan.pdf"
    p.write_bytes(b"%PDF-1.4")
    with pytest.raises(tables.TableError, match="scanned_pdf_needs_ocr"):
        ocr.scanned_pdf_text(p, which=lambda n: None if n == "pdftoppm" else f"/usr/bin/{n}", run=fake_run(), env={})


def test_invoice_photo_goes_through_ocr_keeps_the_sum_checks_and_says_to_check_the_paper(tmp_path, monkeypatch):
    p = tmp_path / "invoice.jpg"
    p.write_bytes(b"\xff\xd8\xff")
    monkeypatch.setattr(ocr, "image_text", lambda path: TEXT.replace("325.00", "352.00"))
    inv = invoice.read_invoice(p)
    assert inv.ocr and inv.number == "INV-2026-0042"
    assert not inv.ok and any("Olive oil" in x for x in inv.problems)   # a misread digit is caught, not fixed
    out = invoice.render(inv)
    assert "OCR" in out and "الورقة" in out


def test_text_pdf_does_not_touch_ocr(tmp_path, monkeypatch):
    p = tmp_path / "a.pdf"
    p.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(invoice, "_text_layer", lambda path: TEXT)

    def boom(path):
        raise AssertionError("OCR called on a text PDF")
    monkeypatch.setattr(ocr, "scanned_pdf_text", boom)
    inv = invoice.read_invoice(p)
    assert inv.ok and not inv.ocr and "OCR" not in invoice.render(inv)


def test_runner_explains_each_ocr_refusal_in_arabic(tmp_path, monkeypatch):
    p = tmp_path / "a.png"
    p.write_bytes(b"png")
    for code in ("image_needs_ocr", "ocr_failed", "ocr_no_text", "image_format_not_supported"):
        def raise_(path, code=code):
            raise tables.TableError(code)
        monkeypatch.setattr(ocr, "image_text", raise_)
        msg, out = runner.invoice_file(p)
        assert out is None and code not in msg and ("OCR" in msg or "صيغة" in msg)


@pytest.mark.skipif(not ocr.available(), reason="tesseract with ara+eng is not installed here")
def test_real_tesseract_reads_a_printed_invoice_line(tmp_path):
    PIL = pytest.importorskip("PIL.Image")
    from PIL import ImageDraw
    img = PIL.new("L", (1400, 200), 255)
    ImageDraw.Draw(img).text((20, 80), "Olive oil 1L 10 32.50 325.00", fill=0)
    p = tmp_path / "line.png"
    img.resize((2800, 400)).save(p)
    assert "325" in ocr.image_text(p)
