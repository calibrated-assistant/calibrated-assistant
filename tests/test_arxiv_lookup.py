"""arXiv lookup by id. No network: httpx.MockTransport answers with a fixed Atom feed built from the request's ids."""
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from calibrated_assistant import ai_radar as ar
from calibrated_assistant import arxiv_lookup as al
from calibrated_assistant.books import Library

PAPERS = {
    "1706.04599": ("On Calibration of Modern Neural Networks", "2017-06-14T17:47:00Z",
                   ["Chuan Guo", "Geoff Pleiss", "Yu Sun", "Kilian Q. Weinberger"]),
    "2409.19839": ("ForecastBench: A Dynamic Benchmark of AI Forecasting Capabilities", "2024-09-30T00:41:51Z",
                   ["Ezra Karger", "Houtan Bastani"]),
    "2601.15778": ("Agentic Confidence Calibration", "2026-01-22T09:08:25Z",
                   ["Jiaxin Zhang", "Caiming Xiong", "Chien-Sheng Wu"]),
    "2503.13657": ("Why Do Multi-Agent LLM Systems Fail?", "2025-03-17T00:00:00Z", ["Mert Cemri"]),
}


def feed(ids: list[str]) -> bytes:
    entries = []
    for i in ids:
        if i not in PAPERS:                                      # arXiv answers an unknown id with an error entry
            entries.append("<entry><id>http://arxiv.org/api/errors#incorrect_id_format_for_" + i + "</id>"
                           "<title>Error</title><summary>incorrect id format</summary></entry>")
            continue
        title, pub, authors = PAPERS[i]
        entries.append(f"<entry><id>http://arxiv.org/abs/{i}v2</id><published>{pub}</published>"
                       f"<updated>{pub}</updated><title>{title}</title><summary>Abstract of {i}, long enough.</summary>"
                       + "".join(f"<author><name>{a}</name></author>" for a in authors) + "</entry>")
    return ('<?xml version="1.0" encoding="UTF-8"?><feed xmlns="http://www.w3.org/2005/Atom">'
            + "".join(entries) + "</feed>").encode()


def make(tmp_path, daily=al.LOOKUP_DAILY):
    calls = []

    def handler(request: httpx.Request):
        calls.append(str(request.url))
        assert request.method == "GET" and request.url.host == "export.arxiv.org"
        ids = parse_qs(urlsplit(str(request.url)).query)["id_list"][0].split(",")
        return httpx.Response(200, content=feed(ids))

    fetcher = ar.ArxivFetcher(transport=httpx.MockTransport(handler), sleep=lambda s: None)
    return al.Lookup(ar.RadarStore(tmp_path / "radar.sqlite3"), fetcher=fetcher, daily=daily), calls


# ---------------------------------------------------------------- ids and parsing (no network)

@pytest.mark.parametrize("raw,want", [
    ("1706.04599", "1706.04599"), ("arXiv:1706.04599v3", "1706.04599"), ("arxiv: 2409.19839", "2409.19839"),
    ("https://arxiv.org/abs/2601.15778", "2601.15778"), ("https://arxiv.org/pdf/2601.15778v1.pdf", "2601.15778"),
    ("hep-th/9901001", "hep-th/9901001"), ("2503…", None), ("2503", None), ("not an id", None), ("", None)])
def test_normalize_id(raw, want):
    assert al.normalize_id(raw) == want


def test_lookup_url_passes_the_radar_url_check():
    assert ar.check_url(al.lookup_url(["1706.04599", "2409.19839"])).startswith("https://export.arxiv.org/api/query?")


def test_parse_request_lines_pipes_and_semicolons():
    assert al.parse_request("1706.04599 2305.14975") == [("1706.04599", "", ""), ("2305.14975", "", "")]
    assert al.parse_request("1706.04599 | On Calibration | 2017; 2409.19839 | ForecastBench") == [
        ("1706.04599", "On Calibration", "2017"), ("2409.19839", "ForecastBench", "")]
    assert al.parse_request("1706.04599 | t | not-a-year") == [("1706.04599", "t", "")]


def test_title_similarity_accepts_short_name_and_dashes():
    assert al.title_similarity("ForecastBench", PAPERS["2409.19839"][0]) == 1.0
    assert al.title_similarity("Approaching Human‑Level Forecasting", "Approaching Human-Level Forecasting") == 1.0
    assert al.title_similarity("Agentic Confidence Calibration", "Why Do Multi-Agent LLM Systems Fail?") < 0.5


# ---------------------------------------------------------------- verdicts

def test_verified_found_mismatch_not_found_bad_id(tmp_path):
    lk, calls = make(tmp_path)
    out = lk.check([("1706.04599", "On Calibration of Modern Neural Networks", "2017"),
                    ("2409.19839", "", ""),
                    ("2503.13657", "Agentic Confidence Calibration", ""),     # Othman's real mix-up
                    ("1706.04599", "On Calibration of Modern Neural Networks", "2016"),
                    ("9999.99999", "Some Paper", ""),
                    ("2503…", "", "")])
    assert [c.status for c in out] == ["verified", "found", "mismatch", "mismatch", "not_found", "bad_id"]
    assert out[2].title == "Why Do Multi-Agent LLM Systems Fail?" and out[2].notes == ["title"]
    assert out[3].notes == ["year"] and out[3].year == "2017"
    assert out[0].url == "https://arxiv.org/abs/1706.04599" and out[4].url == ""
    assert len(calls) == 1                                       # one request for all, duplicates sent once
    assert parse_qs(urlsplit(calls[0]).query)["id_list"][0] == "1706.04599,2409.19839,2503.13657,9999.99999"


def test_batches_and_daily_limit(tmp_path):
    lk, calls = make(tmp_path, daily=2)
    ids = [(f"2601.{10000 + i}", "", "") for i in range(al.BATCH + 1)]
    lk.check(ids)
    assert len(calls) == 2 and lk.left_today() == 0
    with pytest.raises(ar.RadarError, match="limit"):
        lk.check([("1706.04599", "", "")])
    assert len(calls) == 2


def test_only_bad_ids_make_no_request(tmp_path):
    lk, calls = make(tmp_path)
    assert [c.status for c in lk.check([("nope", "", "")])] == ["bad_id"] and calls == []


# ---------------------------------------------------------------- library

def test_add_to_library_as_preprint_once(tmp_path):
    lk, _ = make(tmp_path)
    lib = Library(tmp_path / "books")
    good, bad = lk.check([("1706.04599", "On Calibration of Modern Neural Networks", ""),
                          ("2503.13657", "Agentic Confidence Calibration", "")])
    bid = al.add_to_library(lib, good)
    meta = lib.get(bid)
    assert meta.source_kind == "preprint" and meta.source_url == "https://arxiv.org/abs/1706.04599"
    assert meta.added_by == "lookup"
    assert al.add_to_library(lib, good) == bid and len(lib.list()) == 1      # a second add writes nothing
    with pytest.raises(ValueError):
        al.add_to_library(lib, bad)                                          # a mismatch is never added


def test_report_is_one_item_per_line_without_ellipsis(tmp_path):
    lk, _ = make(tmp_path)
    out = lk.check([("2503.13657", "Agentic Confidence Calibration", ""), ("1706.04599", "", "")])
    text = al.report_ar(out, {"1706.04599": "انضاف للمكتبة كبحث أولي (أعلى ثقة 70%): b1"})
    assert "⚠️ مش مطابق: 2503.13657" in text and "العنوان الحقيقي: Why Do Multi-Agent LLM Systems Fail?" in text
    assert "انضاف للمكتبة" in text and "…" not in text


# ---------------------------------------------------------------- Telegram

def test_telegram_verify_and_addarxiv(tmp_path, monkeypatch):
    monkeypatch.setenv("OTHMAN_DATA_DIR", str(tmp_path / "data"))
    from test_telegram import OWNER, make_bot, upd
    bot, api, _ = make_bot(tmp_path / "bot")
    bot.handle_update(upd(1, OWNER, "/verify 1706.04599"))
    assert "مش مفعّل" in api.texts()[-1]
    bot.lookup, calls = make(tmp_path)
    bot.library = Library(tmp_path / "books")
    bot.handle_update(upd(2, OWNER, "/verify"))
    assert "مثال" in api.texts()[-1] and calls == []
    bot.handle_update(upd(3, OWNER, "/verify 2503.13657 | Agentic Confidence Calibration"))
    assert "مش مطابق" in api.texts()[-1] and bot.library.list() == []      # /verify never adds
    bot.handle_update(upd(4, OWNER, "/addarxiv 1706.04599 9999.99999"))
    last = api.texts()[-1]
    assert "انضاف للمكتبة" in last and "مش موجود على arXiv" in last and "باقي اليوم" in last
    assert [b.source_url for b in bot.library.list()] == ["https://arxiv.org/abs/1706.04599"]
