"""Mocked tests for multilingual OCR script detection, routing, and language detection."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from calibrated_assistant.commerce import ocr
from calibrated_assistant.commerce.tables import TableError


def _fake_run(langs_out: str, osd_script: str = "", osd_conf: float = 10.0, text_by_lang: dict[str, str] | None = None):
    calls: list[list[str]] = []
    text_by_lang = text_by_lang or {}

    def run(cmd, **kwargs):
        calls.append(list(cmd))
        if "--list-langs" in cmd:
            return SimpleNamespace(returncode=0, stdout=langs_out, stderr="")
        if "--psm" in cmd and "0" in cmd:
            if not osd_script:
                return SimpleNamespace(returncode=1, stdout="", stderr="Too few characters")
            return SimpleNamespace(
                returncode=0,
                stdout=f"Orientation in degrees: 0\nScript: {osd_script}\nScript confidence: {osd_conf}\n",
                stderr="",
            )
        if "-l" in cmd:
            lang_arg = cmd[cmd.index("-l") + 1]
            out = text_by_lang.get(lang_arg, "")
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return run, calls


def test_osd_routes_hebrew_image_to_heb_eng(tmp_path: Path):
    img = tmp_path / "receipt.png"
    img.write_bytes(b"fake")
    run, calls = _fake_run(
        "List of available languages:\nara\neng\nheb\nosd\n",
        osd_script="Hebrew",
        osd_conf=12.5,
        text_by_lang={"heb+eng": "חשבונית מס קבלה סהכ 150 שח"},
    )
    text, lang = ocr.image_text_with_lang(img, which=lambda _: "/usr/bin/tesseract", run=run)
    assert "חשבונית" in text
    assert lang == "he"
    ocr_cmds = [c for c in calls if "-l" in c]
    assert ocr_cmds[-1][ocr_cmds[-1].index("-l") + 1] == "heb+eng"


def test_osd_routes_russian_and_japanese(tmp_path: Path):
    img = tmp_path / "doc.jpg"
    img.write_bytes(b"fake")
    run_ru, calls_ru = _fake_run(
        "ara\neng\nrus\njpn\nosd\n",
        osd_script="Cyrillic",
        osd_conf=9.0,
        text_by_lang={"rus+eng": "Привет мир, это документ"},
    )
    text_ru, lang_ru = ocr.image_text_with_lang(img, which=lambda _: "/usr/bin/tesseract", run=run_ru)
    assert lang_ru == "ru"
    assert "Привет" in text_ru

    run_ja, _ = _fake_run(
        "ara\neng\nrus\njpn\nosd\n",
        osd_script="Japanese",
        osd_conf=8.5,
        text_by_lang={"jpn+eng": "これは日本語のテストです"},
    )
    text_ja, lang_ja = ocr.image_text_with_lang(img, which=lambda _: "/usr/bin/tesseract", run=run_ja)
    assert lang_ja == "ja"
    assert "日本語" in text_ja


def test_try_and_score_fallback_when_osd_missing(tmp_path: Path):
    img = tmp_path / "hebrew_no_osd.png"
    img.write_bytes(b"fake")
    # No osd installed: ara+eng returns garbage, heb+eng returns clean Hebrew
    run, calls = _fake_run(
        "ara\neng\nheb\n",
        osd_script="",
        text_by_lang={
            "ara+eng": "|| .. ??",
            "heb+eng": "שלום עולם זהו מסמך רשמי לבדיקה",
        },
    )
    text, lang = ocr.image_text_with_lang(img, which=lambda _: "/usr/bin/tesseract", run=run)
    assert lang == "he"
    assert "שלום" in text
    assert any("-l" in c and c[c.index("-l") + 1] == "heb+eng" for c in calls)


@pytest.mark.parametrize(
    ("sample", "expected"),
    [
        ("مرحبا بك في نظام عثمان للبحث", "ar"),
        ("Hello world, this is an English document.", "en"),
        ("שלום, זו בדיקה בעברית", "he"),
        ("Привет, это тест на русском языке", "ru"),
        ("これは日本語の文章です", "ja"),
        ("안녕하세요 한국어 테스트입니다", "ko"),
        ("这是一个中文测试文档", "zh"),
        ("नमस्ते यह हिंदी परीक्षण है", "hi"),
        ("Γεια σας αυτό είναι ένα ελληνικό κείμενο", "el"),
        ("Bu bir Türkçe test metnidir ve çok güzel", "tr"),
        ("Bonjour, le chat est dans la maison pour une heure", "fr"),
        ("Das ist ein deutscher Text und er ist nicht lang", "de"),
        ("Hola, el documento es para los usuarios con acceso", "es"),
        ("Ciao, il documento della azienda sono pronti per te", "it"),
        ("این یک متن فارسی برای پژوهش و گزارش است پچژگک", "fa"),
        ("یہ ایک اردو ٹیسٹ دستاویز ہے ٹڈڑںےھ", "ur"),
    ],
)
def test_detect_text_language(sample: str, expected: str):
    assert ocr.detect_text_language(sample) == expected


def test_backwards_compatible_with_only_ara_eng(tmp_path: Path):
    img = tmp_path / "inv.png"
    img.write_bytes(b"fake")
    run, _ = _fake_run("ara\neng\n", text_by_lang={"ara+eng": "فاتورة رقم 123"})
    assert ocr.available(which=lambda _: "/usr/bin/tesseract", run=run)
    assert "فاتورة" in ocr.image_text(img, which=lambda _: "/usr/bin/tesseract", run=run)


def test_unsupported_ext_still_raises(tmp_path: Path):
    f = tmp_path / "photo.heic"
    f.write_bytes(b"fake")
    with pytest.raises(TableError, match="image_format_not_supported"):
        ocr.image_text_with_lang(f, which=lambda _: "/usr/bin/tesseract")
