"""Local OCR for images and scanned PDFs, with Tesseract (multilingual auto-detection).

Optional and offline: it calls the `tesseract` program (and `pdftoppm` from poppler for scanned PDFs) on this machine.
No file leaves the machine and no Python package is needed. When the programs or the baseline Arabic/English data are
missing, the caller gets the same clear refusal as before ("image_needs_ocr" / "scanned_pdf_needs_ocr"), never a guess.

Multilingual support: when additional tessdata packs are installed (e.g. heb, tur, fra, deu, spa, ita, rus, chi_sim,
jpn, kor, hin, urd, fas, por, ell) alongside `osd`, Othman auto-detects the script via Tesseract OSD (`--psm 0`) or
falls back to a fast try-and-score pass, and reports the detected language code.

Turn off with OTHMAN_OCR=0.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .tables import TableError

LANGS = ("ara", "eng")  # minimum baseline required for available()
EXTRA_LANGS = (
    "heb", "tur", "fra", "deu", "spa", "ita", "rus",
    "chi_sim", "jpn", "kor", "hin", "urd", "fas", "por", "ell",
)
ALL_SUPPORTED_LANGS = LANGS + EXTRA_LANGS
MAX_PAGES = 10          # a scanned invoice longer than this is cut, and the report says so
DPI = 300
TIMEOUT = 120           # seconds per page / image
OCR_EXT = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp", ".gif"}   # HEIC: tesseract cannot read it

# Mapping from Tesseract OSD script names to candidate tessdata packs (in priority order).
_OSD_SCRIPT_TO_PACKS: dict[str, tuple[str, ...]] = {
    "Arabic": ("ara", "fas", "urd", "eng"),
    "Hebrew": ("heb", "eng"),
    "Cyrillic": ("rus", "eng"),
    "Han": ("chi_sim", "eng"),
    "HanS": ("chi_sim", "eng"),
    "HanT": ("chi_sim", "eng"),
    "Japanese": ("jpn", "eng"),
    "Hiragana": ("jpn", "eng"),
    "Katakana": ("jpn", "eng"),
    "Hangul": ("kor", "eng"),
    "Devanagari": ("hin", "eng"),
    "Greek": ("ell", "eng"),
    "Latin": ("eng", "fra", "deu", "spa", "ita", "tur", "por"),
}

# Non-Latin fallback packs tried in try-and-score mode when OSD is unavailable or inconclusive.
_TRY_SCORE_PACKS = ("heb", "rus", "chi_sim", "jpn", "kor", "hin", "ell")

_OSD_SCRIPT_RE = re.compile(r"Script:\s*([A-Za-z_]+)")
_OSD_CONF_RE = re.compile(r"Script confidence:\s*([0-9.]+)")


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


def available_langs(*, run=subprocess.run) -> set[str]:
    """Installed tessdata language packs (excluding OSD metadata)."""
    return {lg for lg in _langs(run) if lg != "osd"}


def available(*, which=shutil.which, run=subprocess.run, env=None) -> bool:
    """True when tesseract is installed with at least Arabic and English data, and OCR is not turned off."""
    if _off(env) or not which("tesseract"):
        return False
    return set(LANGS) <= _langs(run)


def can_read_scans(*, which=shutil.which, run=subprocess.run, env=None) -> bool:
    return available(which=which, run=run, env=env) and bool(which("pdftoppm"))


def detect_script(image: Path, *, run=subprocess.run) -> tuple[str | None, float]:
    """Detect script name and confidence via Tesseract OSD (--psm 0). Returns (None, 0.0) if OSD fails."""
    try:
        r = run(["tesseract", str(image), "stdout", "--psm", "0"],
                capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None, 0.0
    blob = (r.stdout or "") + "\n" + (r.stderr or "")
    ms = _OSD_SCRIPT_RE.search(blob)
    if not ms:
        return None, 0.0
    mc = _OSD_CONF_RE.search(blob)
    try:
        conf = float(mc.group(1)) if mc else 0.0
    except ValueError:
        conf = 0.0
    return ms.group(1), conf


def _select_langs(image: Path, installed: set[str], *, run=subprocess.run) -> list[str]:
    """Choose tesseract -l language packs for an image using OSD when available, else default ara+eng."""
    if "osd" in installed and any(p in installed for p in EXTRA_LANGS):
        script, conf = detect_script(image, run=run)
        if script and script in _OSD_SCRIPT_TO_PACKS and conf >= 0.5:
            if script == "Arabic":
                # Keep Arabic+English primary so invoice/Arabic OCR stays fast & sharp; add fas/urd only if installed
                # Wait: combining ara+eng is clean; if user has Persian/Urdu text, detect_text_language still classifies it.
                packs = [p for p in ("ara", "eng") if p in installed]
                for extra in ("fas", "urd"):
                    if extra in installed and extra not in packs:
                        packs.append(extra)
                if packs:
                    return packs
            elif script == "Latin":
                packs = [p for p in _OSD_SCRIPT_TO_PACKS["Latin"] if p in installed]
                if packs:
                    return packs
            else:
                packs = [p for p in _OSD_SCRIPT_TO_PACKS[script] if p in installed]
                if packs:
                    return packs
    return [p for p in LANGS if p in installed] or list(LANGS)


def _text_quality_score(text: str) -> float:
    """Heuristic readability score for try-and-score OCR fallback (higher = more real letters/words, less noise)."""
    t = (text or "").strip()
    if not t:
        return 0.0
    letters = sum(1 for ch in t if ch.isalpha())
    digits = sum(1 for ch in t if ch.isdigit())
    non_space = sum(1 for ch in t if not ch.isspace())
    if non_space == 0:
        return 0.0
    ratio = (letters + digits) / non_space
    # Reward both letter count and clean letter ratio; penalize garbage symbols
    return letters * ratio


def detect_text_language(text: str) -> str:
    """Lightweight language detection returning an ISO 639-1 code (ar, en, he, tr, fr, de, es, it, ru, zh, ja, ko, hi, ur, fa, pt, el, unknown)."""
    t = (text or "").strip()
    if not t:
        return "unknown"

    counts = {
        "ar": 0, "he": 0, "ru": 0, "zh": 0, "ja": 0, "ko": 0, "hi": 0, "el": 0, "latin": 0,
    }
    fa_chars = 0
    ur_chars = 0
    for ch in t:
        cp = ord(ch)
        if 0x0600 <= cp <= 0x06FF or 0x0750 <= cp <= 0x077F or 0x08A0 <= cp <= 0x08FF:
            counts["ar"] += 1
            if ch in "پچژگک":
                fa_chars += 1
            if ch in "ٹڈڑںےھ":
                ur_chars += 1
        elif 0x0590 <= cp <= 0x05FF:
            counts["he"] += 1
        elif 0x0400 <= cp <= 0x04FF:
            counts["ru"] += 1
        elif 0x3040 <= cp <= 0x30FF:
            counts["ja"] += 1
        elif 0xAC00 <= cp <= 0xD7AF or 0x1100 <= cp <= 0x11FF:
            counts["ko"] += 1
        elif 0x4E00 <= cp <= 0x9FFF:
            counts["zh"] += 1
        elif 0x0900 <= cp <= 0x097F:
            counts["hi"] += 1
        elif 0x0370 <= cp <= 0x03FF:
            counts["el"] += 1
        elif ch.isalpha() and cp < 0x0250:
            counts["latin"] += 1

    # Japanese uses Hiragana/Katakana + Kanji (0x4E00-0x9FFF)
    if counts["ja"] >= 2:
        return "ja"

    non_latin = {k: v for k, v in counts.items() if k != "latin" and v > 0}
    if non_latin:
        top_script, top_n = max(non_latin.items(), key=lambda kv: kv[1])
        if top_n >= max(2, counts["latin"] * 0.25):
            if top_script == "ar":
                if ur_chars >= 2 and ur_chars > fa_chars:
                    return "ur"
                if fa_chars >= 2:
                    return "fa"
                return "ar"
            return top_script

    if counts["latin"] < 2:
        return "unknown"

    low = " " + re.sub(r"[^\w\sàâçéèêëîïôûùüÿñäößığşçáíóúãõ]", " ", t.lower()) + " "
    # Distinct Latin diacritics & high-signal stopwords
    if any(ch in low for ch in "ğış") or any(w in low for w in (" ve ", " bir ", " için ", " bu ", " ile ")):
        return "tr"
    if "ß" in low or any(w in low for w in (" und ", " der ", " die ", " das ", " ist ", " nicht ", " mit ")):
        return "de"
    if any(w in low for w in (" le ", " la ", " les ", " des ", " est ", " une ", " pour ", " dans ", " avec ")):
        return "fr"
    if any(w in low for w in (" el ", " los ", " las ", " que ", " para ", " por ", " con ", " una ", " del ")):
        return "es"
    if any(w in low for w in (" il ", " gli ", " della ", " delle ", " che ", " per ", " con ", " una ", " sono ")):
        return "it"
    if any(ch in low for ch in "ãõ") or any(w in low for w in (" não ", " para ", " com ", " uma ", " dos ", " das ")):
        return "pt"
    return "en"


def _tesseract(image: Path, run=subprocess.run, *, langs: tuple[str, ...] | list[str] = LANGS) -> str:
    # psm 6: one uniform block of text, which keeps an invoice line («desc qty unit total») on one line
    r = run(["tesseract", str(image), "stdout", "-l", "+".join(langs), "--psm", "6"],
            capture_output=True, text=True, timeout=TIMEOUT, check=False)
    if r.returncode != 0:
        raise TableError("ocr_failed")
    return r.stdout


def _ocr_image_auto(image: Path, installed: set[str], *, run=subprocess.run) -> tuple[str, str]:
    """Run OCR with auto-detected language packs; falls back to try-and-score if OSD is unavailable and score is low."""
    chosen = _select_langs(image, installed, run=run)
    text = _tesseract(image, run=run, langs=chosen)
    best_text = text
    best_score = _text_quality_score(text)

    # If OSD was not installed and default ara+eng yielded very weak text, try installed non-Latin script packs
    if "osd" not in installed and best_score < 12.0:
        for pack in _TRY_SCORE_PACKS:
            if pack not in installed:
                continue
            try:
                cand = _tesseract(image, run=run, langs=[pack, "eng"] if "eng" in installed else [pack])
            except TableError:
                continue
            sc = _text_quality_score(cand)
            if sc > best_score:
                best_score = sc
                best_text = cand

    return best_text, detect_text_language(best_text)


def image_text_with_lang(path: Path, *, which=shutil.which, run=subprocess.run, env=None) -> tuple[str, str]:
    """Read an image via OCR with automatic script/language detection. Returns (text, iso_lang)."""
    p = Path(path)
    if p.suffix.lower() not in OCR_EXT:
        raise TableError("image_format_not_supported")
    if _off(env) or not which("tesseract"):
        raise TableError("image_needs_ocr")
    installed = _langs(run)
    if not (set(LANGS) <= installed):
        raise TableError("image_needs_ocr")
    text, lang = _ocr_image_auto(p, installed, run=run)
    if not text.strip():
        raise TableError("ocr_no_text")
    return text, lang


def image_text(path: Path, *, which=shutil.which, run=subprocess.run, env=None) -> str:
    text, _lang = image_text_with_lang(path, which=which, run=run, env=env)
    return text


def scanned_pdf_text_with_lang(path: Path, *, which=shutil.which, run=subprocess.run, env=None) -> tuple[str, bool, str]:
    """Text of a scanned PDF, page by page, with auto-detected language. Returns (text, cut, iso_lang)."""
    if _off(env) or not which("tesseract") or not which("pdftoppm"):
        raise TableError("scanned_pdf_needs_ocr")
    installed = _langs(run)
    if not (set(LANGS) <= installed):
        raise TableError("scanned_pdf_needs_ocr")
    with tempfile.TemporaryDirectory(prefix="othman-ocr-") as tmp:
        r = run(["pdftoppm", "-r", str(DPI), "-png", "-l", str(MAX_PAGES + 1), str(path), str(Path(tmp) / "page")],
                capture_output=True, text=True, timeout=TIMEOUT * 2, check=False)
        pages = sorted(Path(tmp).glob("page*.png"))
        if r.returncode != 0 or not pages:
            raise TableError("ocr_failed")
        cut = len(pages) > MAX_PAGES
        page_texts = [_ocr_image_auto(pg, installed, run=run)[0] for pg in pages[:MAX_PAGES]]
        text = "\n".join(page_texts)
    if not text.strip():
        raise TableError("ocr_no_text")
    return text, cut, detect_text_language(text)


def scanned_pdf_text(path: Path, *, which=shutil.which, run=subprocess.run, env=None) -> tuple[str, bool]:
    """Text of a scanned PDF, page by page. Returns (text, cut) where cut is True when pages after MAX_PAGES were skipped."""
    text, cut, _lang = scanned_pdf_text_with_lang(path, which=which, run=run, env=env)
    return text, cut
