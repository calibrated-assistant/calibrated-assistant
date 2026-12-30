"""Tests for Othman v1.3 fixes:
1. Arabic OCR invoice parsing (RTL order, Arabic-Indic digits, DD-MM-YYYY dates, labels).
2. Free keyless web search (DuckDuckGo HTML/Lite + Wikipedia + Wikidata), read-only URL opening,
   >=2-source claim verification with citations, and natural-language routing in telegram_bot.
3. Numbers check (افحص الأرقام): clause splitting, scale words (ألف/مليون/مليار), quantity-type conflict guard.
4. Answer freshness (no calling old stats 'اليوم'), live public Mizan passport (read-only, no key),
   and short plain-Arabic user conflict notes without file paths/internal titles.
All HTTP is mocked (zero network).
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from calibrated_assistant import answer_rules, calibration, config, daily_memory, fact_check, persistent_memory, web_eyes
from calibrated_assistant.commerce import invoice, ocr
from test_telegram import OWNER, FakeLlm, make_bot, upd


# ================================================================ 1. Arabic OCR invoice parsing

def test_arabic_ocr_rtl_order_and_dd_mm_yyyy_date():
    # Exact visual RTL output from tesseract --psm 6 on the 30 Dec live test invoice
    text = "\n".join([
        "1234 فاتورة رقم",
        "30-12-2026 التاريخ",
        "سوبرماركت سلفيت",
        "150.00 المجموع الفرعي",
        "150.00 الإجمالي",
        "Invoice No 1234",
        "Salfit Supermarket",
        "Olive Oil 3 10.00 30.00",
        "Total 150.00",
    ])
    inv = invoice.parse_text(text, "ocr_test_1230.png")
    assert inv.number == "1234"
    assert inv.date == "30-12-2026"
    assert inv.subtotal == Decimal("150.00")
    assert inv.total == Decimal("150.00")
    assert len(inv.items) == 1
    # Subtotal was parsed (150.00), so subtotal+tax == total; the mismatch is items (30.00) vs subtotal (150.00)
    assert any("lines add up to 30.00, subtotal says 150.00" in p for p in inv.problems)
    assert not any("subtotal 30.00" in p for p in inv.problems)


def test_arabic_ocr_indic_digits_and_full_rtl_invoice():
    text = "\n".join([
        "٩٨٧٦ رقم الفاتورة",
        "٣٠/١٢/٢٠٢٦ التاريخ",
        "زيت زيتون ٣ ٥٠٫٠٠ ١٥٠٫٠٠",
        "١٥٠٫٠٠ المجموع الفرعي",
        "٢٤٫٠٠ الضريبة 16%",
        "١٧٤٫٠٠ الإجمالي",
    ])
    inv = invoice.parse_text(text, "arabic_rtl.png")
    assert inv.number == "9876"
    assert inv.date == "30/12/2026"
    assert inv.subtotal == Decimal("150.00")
    assert inv.tax == Decimal("24.00")
    assert inv.total == Decimal("174.00")
    assert len(inv.items) == 1
    assert inv.items[0].qty == Decimal("3")
    assert inv.items[0].unit == Decimal("50.00")
    assert inv.items[0].total == Decimal("150.00")
    assert inv.ok


def test_arabic_ocr_rtl_item_line_order():
    text = "\n".join([
        "التاريخ: 2026-12-30",
        "30.00 10.00 3 زيت زيتون",
        "30.00 المجموع الفرعي",
        "30.00 المجموع",
    ])
    inv = invoice.parse_text(text, "rtl_item.png")
    assert inv.date == "2026-12-30"
    assert len(inv.items) == 1
    assert inv.items[0].desc == "زيت زيتون"
    assert inv.items[0].qty == Decimal("3")
    assert inv.items[0].unit == Decimal("10.00")
    assert inv.items[0].total == Decimal("30.00")
    assert inv.ok


@pytest.mark.skipif(not ocr.available() or not Path("/workspace/t60/ocr_test_1230.png").exists(),
                    reason="tesseract ara+eng or live test image not installed")
def test_optional_live_tesseract_on_test_image():
    inv = invoice.read_invoice(Path("/workspace/t60/ocr_test_1230.png"))
    assert inv.number == "1234"
    assert inv.date == "30-12-2026"
    assert inv.subtotal == Decimal("150.00")
    assert inv.total == Decimal("150.00")


# ================================================================ 2. Free web search, open URL, verify, routing

DDG_SAMPLE_HTML = """
<html><body>
<div class="result">
  <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.apple.com%2Fhistory">Apple History - Official</a>
  <a class="result__snippet">Apple Inc. was founded in 1976 in Cupertino, California.</a>
</div>
<div class="result">
  <a class="result__a" href="https://www.britannica.com/topic/Apple-Inc">Apple Inc. | Britannica</a>
  <a class="result__snippet">Apple Inc., American technology company founded in 1976 by Steve Jobs.</a>
</div>
</body></html>
"""


def test_ddg_html_parsing_and_redirect_unwrap():
    hits = web_eyes.parse_ddg_html(DDG_SAMPLE_HTML, k=5)
    assert len(hits) == 2
    assert hits[0].url == "https://www.apple.com/history"
    assert hits[0].domain == "apple.com"
    assert "1976" in hits[0].snippet
    assert hits[1].url == "https://www.britannica.com/topic/Apple-Inc"
    assert hits[1].domain == "britannica.com"


def test_open_url_reads_page_and_blocks_ssrf_and_robots():
    def fake_fetch(url, method="GET", timeout=10.0):
        if url.endswith("/robots.txt"):
            return 200, "text/plain", "User-agent: *\nDisallow: /private\n"
        if url == "https://qants.fyi/" or url == "https://qants.fyi":
            return 200, "text/html", (
                "<html><head><title>QANTS — Mizan Calibration</title>"
                "<meta name='description' content='Independent calibration referee for AI agents.'>"
                "</head><body><h1>Mizan Calibration</h1><p>Public ledger for AI agents.</p></body></html>"
            )
        return 404, "text/plain", "not found"

    pg = web_eyes.open_url("https://qants.fyi/", fetcher=fake_fetch)
    assert pg.ok
    assert "QANTS" in pg.title
    rendered = web_eyes.render_open_url(pg, lang="ar")
    assert "https://qants.fyi" in rendered and "QANTS" in rendered and "Public ledger" in rendered

    blocked_priv = web_eyes.open_url("http://127.0.0.1/admin", fetcher=fake_fetch)
    assert not blocked_priv.ok

    blocked_robots = web_eyes.open_url("https://qants.fyi/private", fetcher=fake_fetch)
    assert not blocked_robots.ok
    assert "robots.txt" in blocked_robots.error

    unreachable = web_eyes.open_url("https://qants.fyi/missing", fetcher=fake_fetch)
    assert not unreachable.ok
    assert "ما قدرت أفتح الرابط" in web_eyes.render_open_url(unreachable, lang="ar")


def test_verify_claim_requires_two_independent_sources():
    def fake_fetch_two(url, method="GET", timeout=10.0):
        if "duckduckgo.com" in url:
            return 200, "text/html", DDG_SAMPLE_HTML
        return 404, "text/plain", ""

    res = web_eyes.verify_claim("Apple Inc. was founded in 1976", lang="ar", fetcher=fake_fetch_two)
    assert len(res.claims) == 1
    assert res.claims[0].status == fact_check.PROVEN
    assert res.claims[0].independent_support >= 2
    txt = web_eyes.render_verification(res, lang="ar")
    assert "مثبت" in txt and "https://www.apple.com/history" in txt and "https://www.britannica.com/topic/Apple-Inc" in txt

    # Only 1 source -> cannot be marked مثبت
    one_html = """<a class="result__a" href="https://www.apple.com/history">Apple</a>
                  <a class="result__snippet">Apple Inc. was founded in 1976.</a>"""

    def fake_fetch_one(url, method="GET", timeout=10.0):
        if "duckduckgo.com" in url:
            return 200, "text/html", one_html
        return 404, "text/plain", ""

    res1 = web_eyes.verify_claim("Apple Inc. was founded in 1976", lang="ar", fetcher=fake_fetch_one)
    assert res1.claims[0].status == fact_check.NONE
    assert "مصدر واحد" in res1.claims[0].note

    # Unreachable -> honest abstention
    def fake_fetch_down(url, method="GET", timeout=10.0):
        raise RuntimeError("offline")

    res0 = web_eyes.verify_claim("Apple Inc. was founded in 1976", lang="ar", fetcher=fake_fetch_down)
    assert res0.reachable_sources == 0
    assert "ما قدرت أوصل لمصادر حية" in web_eyes.render_verification(res0, lang="ar")


def test_natural_language_web_intent_routing_in_bot(tmp_path):
    assert web_eyes.detect_web_intent("شوف موقع https://qants.fyi/ واحكيلي شو بتشوف فيه") == ("open_url", "https://qants.fyi/")
    assert web_eyes.detect_web_intent("ابحث عن سعر الذهب اليوم") == ("search", "سعر الذهب اليوم")
    assert web_eyes.detect_web_intent("تحقق من أن آبل تأسست سنة 1976") == ("verify", "أن آبل تأسست سنة 1976")
    assert web_eyes.detect_web_intent("افحص الأرقام: آبل تأسست 1976") is None   # stays numbers check

    bot, api, _ = make_bot(tmp_path, model=FakeLlm())

    def fake_fetch(url, method="GET", timeout=10.0):
        if url.endswith("/robots.txt"):
            return 200, "text/plain", ""
        if "qants.fyi" in url:
            return 200, "text/html", (
                "<html><head><title>QANTS Live Site</title></head>"
                "<body><h1>Mizan Referee</h1><p>Calibration ledger live page.</p></body></html>"
            )
        if "duckduckgo.com" in url:
            return 200, "text/html", DDG_SAMPLE_HTML
        return 404, "text/plain", ""

    bot.web_fetcher = fake_fetch
    bot.handle_update(upd(1, OWNER, "شوف موقع https://qants.fyi/ واحكيلي شو بتشوف فيه"))
    reply = api.sent[-1][1]
    assert "QANTS Live Site" in reply and "Calibration ledger live page" in reply
    assert "Lesson:" not in reply

    bot.handle_update(upd(2, OWNER, "ابحث عن Apple history"))
    search_reply = api.sent[-1][1]
    assert "https://www.apple.com/history" in search_reply


# ================================================================ 3. Numbers check false conflicts

def test_numbers_check_splits_clauses_parses_scales_and_avoids_false_conflicts():
    report = "تأسست شركة آبل سنة 1976، وعدد سكان فلسطين حوالي 5 مليون نسمة."
    clauses = fact_check.split_clauses(report)
    assert len(clauses) == 2

    q_pop = fact_check.extract_quantities(clauses[1])
    assert len(q_pop) == 1
    assert q_pop[0].display == "5 مليون"
    assert q_pop[0].value == 5_000_000.0
    assert q_pop[0].kind == "population"

    # Unrelated numbers from the wrong Wikipedia article (year 2026, unscaled 15.5) MUST NOT trigger false conflicts
    wrong_src = [fact_check.Source("Wikipedia (ar): فلسطينيون", "url",
                                   "يبلغ عدد الفلسطينيين حول العالم في عام 2026 نحو 15.5 وفق تقديرات مختلفة.")]
    res_wrong = fact_check.check_report(report, wrong_src)
    statuses = [nc.status for lc in res_wrong for nc in lc.numbers]
    assert fact_check.CONFLICT not in statuses
    assert all(st == fact_check.NONE for st in statuses)

    # Matching sources -> both proven
    good_src = [
        fact_check.Source("Wikipedia (ar): أبل", "url", "تأسست شركة آبل في سنة 1976 على يد ستيف جوبز."),
        fact_check.Source("Wikipedia (ar): فلسطين", "url", "يبلغ عدد سكان فلسطين نحو 5.3 مليون نسمة."),
    ]
    res_good = fact_check.check_report(report, good_src)
    assert all(nc.status == fact_check.PROVEN for lc in res_good for nc in lc.numbers)

    # True conflict on same quantity kind (founding year 1980 vs 1976) IS flagged as conflict
    bad_year_src = [
        fact_check.Source("Bad Blog", "url", "تأسست شركة آبل في سنة 1980 في كاليفورنيا."),
    ]
    res_conflict = fact_check.check_report("تأسست شركة آبل سنة 1976.", bad_year_src)
    assert res_conflict[0].numbers[0].status == fact_check.CONFLICT


# ================================================================ 4. Freshness, live passport, clean conflicts

def test_enforce_source_date_rewrites_old_stats_called_today():
    mem_ctx = "[ملف ذاكرة: memory/projects/qants-mizan.md | آخر تحديث: 27/12/2026 حوالي 23:20 بتوقيت القدس]\nالدقة: 55.6%"
    ans = "عندي إحصائيات اليوم (27/12/2026) مثل الدقة 55.6% ومتوسط الثقة 68.1%."
    now_30 = datetime(2026, 12, 30, 13, 30, tzinfo=timezone.utc)
    out = daily_memory.enforce_source_date(ans, mem_ctx, lang="ar", now=now_30)
    assert "إحصائيات اليوم" not in out
    assert "27/12/2026" in out

    # Leaving «اليوم (30/12/2026)» untouched when the date actually IS today
    ans_live_note = "الدقة 55.6%، ولم يُفحص مصدر حي اليوم (30/12/2026)."
    out2 = daily_memory.enforce_source_date(ans_live_note, mem_ctx, lang="ar", now=now_30)
    assert "اليوم (30/12/2026)" in out2


def test_clean_user_conflict_notes_hides_paths_logs_details_and_keeps_cap(caplog):
    verbose = (
        "معرفتي بـ QANTS جيدة: الدقة 55.6%.\n"
        "تعارض غير محسوم من مصدر حي: اختلاف في الحالة بين الذاكرة (memory/projects/qants-mizan.md، بتاريخ 27/12/2026) "
        "والمكتبة («Lesson: كود موقع ميزان (2)» (§1 #2)). لم يُفحص مصدر حي، فتم ترجيح ملف الذاكرة الأحدث.\n"
        "(ثقة 85٪)"
    )
    with caplog.at_level(logging.INFO):
        out, conf = answer_rules.apply_all("شو بتعرف عن QANTS؟", verbose, "", lang="ar")
    assert "memory/projects/qants-mizan.md" not in out
    assert "Lesson: كود موقع ميزان" not in out
    assert "تعارض" in out and "مصدر حي" in out
    assert conf is not None and conf <= 0.70
    assert any("memory/projects/qants-mizan.md" in rec.message for rec in caplog.records)


def test_public_passport_read_only_without_mizan_key(monkeypatch):
    monkeypatch.setenv("MIZAN_API_KEY", "mzk_secret_must_never_be_used")
    seen_urls = []

    def fake_fetch(url, method="GET", timeout=10.0):
        assert method == "GET"
        seen_urls.append(url)
        return 200, "application/json", json.dumps({
            "current_version": "1.3",
            "versions": {
                "1.3": {
                    "status": "provisional",
                    "total_submitted": 5,
                    "total_resolved": 0,
                    "overall": {"answered": 5, "accuracy": None, "mean_confidence": 0.67},
                }
            },
        })

    info = web_eyes.fetch_public_passport(fetcher=fake_fetch)
    assert info is not None
    assert info["version"] == "1.3"
    assert info["submitted"] == 5
    assert seen_urls == [web_eyes.PUBLIC_PASSPORT_URL]
    block = web_eyes.format_public_passport_block(info, lang="ar")
    assert "1.3" in block and web_eyes.PUBLIC_PASSPORT_URL in block
    assert "mzk_secret_must_never_be_used" not in block


# ================================================================ 5. Invariants preserved

def test_invariants_preserved():
    assert calibration.MIZAN_ALPHA == 0.672
    assert calibration.HARD_CAP == 0.95
    assert calibration.UNRESOLVED_CONFLICT_CAP == 0.70
    cfg = config.Config()
    assert cfg.idk_threshold == 0.55
    assert cfg.clamp_hi == 0.95
