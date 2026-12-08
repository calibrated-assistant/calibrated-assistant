"""Telegram buttons: a clearer pool button, «مجمّع» instead of «بركة», and a read-only 📰 Mizan news button."""
from __future__ import annotations

import ast
from pathlib import Path

import httpx

from calibrated_assistant import mizan_news, ui
from calibrated_assistant.voice import spoken_command

SRC = Path(ui.__file__).parent


def test_pool_button_says_it_is_todays_questions_and_a_dry_run():
    labels = dict(ui.TOOLS)
    assert labels["pool"] == "⚖️ أسئلة ميزان اليوم (تجربة)"
    assert labels["mizan_news"] == "📰 أخبار ميزان"


def test_no_baraka_left_in_the_telegram_texts_and_voice_accepts_both_words():
    for name in ("telegram_bot.py", "tg_extras.py", "ui.py"):
        assert "بركة" not in (SRC / name).read_text(encoding="utf-8"), name
    from calibrated_assistant.telegram_bot import TEXT
    assert "مجمّع" in TEXT["ar"]["pool_head"] and "مجمّع" in TEXT["ar"]["help_full"]
    for said in ("المجمّع", "مجمع", "البركة", "بركة", "pool"):
        assert spoken_command(said) == "/pool", said


def _transport(pages: dict, seen: list):
    def handler(req: httpx.Request):
        seen.append(req)
        body = pages.get(str(req.url))
        return httpx.Response(200, text=body) if body is not None else httpx.Response(404, text="nope")
    return httpx.MockTransport(handler)


def test_news_reads_json_rss_or_html_from_qants_fyi_with_the_source_link():
    seen = []
    pages = {"https://qants.fyi/news.json": '{"items": [{"date": "2026-12-08", "title": "Express test is live", '
                                            '"url": "/mizan/express"}]}'}
    out = mizan_news.news_text("ar", {}, transport=_transport(pages, seen))
    assert "2026-12-08: Express test is live" in out and "المصدر: https://qants.fyi/news.json" in out
    rss = ('<rss><channel><item><title>Diwan opens</title><link>https://qants.fyi/diwan</link>'
           '<pubDate>Mon, 07 Dec 2026</pubDate></item></channel></rss>')
    url, items = mizan_news.fetch({"OTHMAN_MIZAN_NEWS_URL": "https://qants.fyi/feed.xml"},
                                  transport=_transport({"https://qants.fyi/feed.xml": rss}, seen))
    assert items[0]["title"] == "Diwan opens" and items[0]["url"] == "https://qants.fyi/diwan"
    page = "<html><h2>New pool format</h2><p>2026-12-05</p><h2>Passport v2</h2></html>"
    _, items = mizan_news.fetch({"OTHMAN_MIZAN_NEWS_URL": "https://qants.fyi/changelog"},
                                transport=_transport({"https://qants.fyi/changelog": page}, seen))
    assert [i["title"] for i in items] == ["New pool format", "Passport v2"] and items[0]["date"] == "2026-12-05"


def test_news_is_read_only_qants_only_no_credentials_and_honest_when_missing():
    seen = []
    out = mizan_news.news_text("ar", {}, transport=_transport({}, seen))
    assert "ما في صفحة أخبار" in out and "https://qants.fyi" in out           # nothing made up
    assert seen and all(r.method == "GET" and r.url.host == "qants.fyi" for r in seen)
    assert all("authorization" not in {k.lower() for k in r.headers} and "cookie" not in
               {k.lower() for k in r.headers} for r in seen)
    out = mizan_news.news_text("ar", {"OTHMAN_MIZAN_NEWS_URL": "https://evil.example/news"},
                               transport=_transport({}, seen))
    assert "ما في صفحة أخبار" in out
    assert not mizan_news.allowed("http://qants.fyi/news") and not mizan_news.allowed("https://qants.fyi.evil.com/")
    assert mizan_news.allowed("https://www.qants.fyi/news")
    redirect = httpx.MockTransport(lambda r: httpx.Response(302, headers={"location": "https://evil.example/x"}))
    assert "ما في صفحة أخبار" in mizan_news.news_text("ar", {"OTHMAN_MIZAN_NEWS_URL": "https://qants.fyi/n"},
                                                       transport=redirect)


def test_news_never_imports_the_mizan_client():
    tree = ast.parse((SRC / "mizan_news.py").read_text(encoding="utf-8"))
    mods = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | \
        {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not mods & {"mcp_client", "pool", ".mcp_client", ".pool"}


def test_news_button_from_the_tools_panel(tmp_path, monkeypatch):
    from test_buttons import cb, mk
    from test_telegram import OWNER
    bot, api, _ = mk(tmp_path)
    monkeypatch.setattr(mizan_news, "news_text", lambda lang, env=None, transport=None: "📰 NEWS OK")
    bot.handle_update(cb(1, OWNER, "t|mizan_news"))
    assert api.texts()[-1] == "📰 NEWS OK"
