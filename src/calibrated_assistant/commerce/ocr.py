"""Local OCR for invoice photos and scanned PDFs, with Tesseract (Arabic + English).

Optional and offline: it calls the `tesseract` program (and `pdftoppm` from poppler for scanned PDFs) on this machine.
No file leaves the machine and no Python package is needed. When the programs or the Arabic/English data are missing,
the caller gets the same clear refusal as before ("image_needs_ocr" / "scanned_pdf_needs_ocr"), never a guess.

Install on Debian/Ubuntu (the Dockerfile does this):  apt-get install tesseract-ocr tesseract-ocr-ara tesseract-ocr-eng poppler-utils
Turn off with OTHMAN_OCR=0.

OCR text can misread a digit, so an invoice read this way is marked `ocr=True` and its report says to check the
numbers against the paper; the line / subtotal / tax checks in `invoice.parse_text` still run on it.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .tables import TableError

LANGS = ("ara", "eng")
MAX_PAGES = 10          # a scanned invoice longer than this is cut, and the report says so
DPI = 300
TIMEOUT = 120           # seconds per page / image
OCR_EXT = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp", ".gif"}   # HEIC: tesseract cannot read it


def _off(env=None) -> bool:
    return str((env or os.environ).get("OTHMAN_OCR", "")).strip().lower() in ("0", "false", "no", "off")


def _langs(run=subprocess.run) -> set[str]:
    try:
        r = run(["tesseract", "--list-langs"], capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return set()
    if r.returncode != 0:
        return set()
    return {ln.strip() for ln in (r.stdout + "\n" + r.stderr).splitlines() if ln.strip() and " " not in ln.strip()}


def available(*, which=shutil.which, run=subprocess.run, env=None) -> bool:
    """True when tesseract is installed with both Arabic and English data, and OCR is not turned off."""
    if _off(env) or not which("tesseract"):
        return False
    return set(LANGS) <= _langs(run)


def can_read_scans(*, which=shutil.which, run=subprocess.run, env=None) -> bool:
    return available(which=which, run=run, env=env) and bool(which("pdftoppm"))


def _tesseract(image: Path, run=subprocess.run) -> str:
    # psm 6: one uniform block of text, which keeps an invoice line («desc qty unit total») on one line
    r = run(["tesseract", str(image), "stdout", "-l", "+".join(LANGS), "--psm", "6"],
            capture_output=True, text=True, timeout=TIMEOUT, check=False)
    if r.returncode != 0:
        raise TableError("ocr_failed")
    return r.stdout


def image_text(path: Path, *, which=shutil.which, run=subprocess.run, env=None) -> str:
    p = Path(path)
    if p.suffix.lower() not in OCR_EXT:
        raise TableError("image_format_not_supported")
    if not available(which=which, run=run, env=env):
        raise TableError("image_needs_ocr")
    text = _tesseract(p, run)
    if not text.strip():
        raise TableError("ocr_no_text")
    return text


def scanned_pdf_text(path: Path, *, which=shutil.which, run=subprocess.run, env=None) -> tuple[str, bool]:
    """Text of a scanned PDF, page by page. Returns (text, cut) where cut is True when pages after MAX_PAGES were skipped."""
    if not can_read_scans(which=which, run=run, env=env):
        raise TableError("scanned_pdf_needs_ocr")
    with tempfile.TemporaryDirectory(prefix="othman-ocr-") as tmp:
        r = run(["pdftoppm", "-r", str(DPI), "-png", "-l", str(MAX_PAGES + 1), str(path), str(Path(tmp) / "page")],
                capture_output=True, text=True, timeout=TIMEOUT * 2, check=False)
        pages = sorted(Path(tmp).glob("page*.png"))
        if r.returncode != 0 or not pages:
            raise TableError("ocr_failed")
        cut = len(pages) > MAX_PAGES
        text = "\n".join(_tesseract(pg, run) for pg in pages[:MAX_PAGES])
    if not text.strip():
        raise TableError("ocr_no_text")
    return text, cut
