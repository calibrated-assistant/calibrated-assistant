"""How Othman writes (Palestinian Arabic, whole sentences, one item per line) and speaks (clean text, numbers said)."""
from __future__ import annotations

import re

import pytest

from calibrated_assistant import wording
from calibrated_assistant.telegram_bot import TEXT, format_pool
from calibrated_assistant.voice import LEVANTINE_VOICES, prepare_for_speech, speakable

TODAY = [  # the real pool of 2026-12-09
    "Will the English Wikipedia article Bitcoin have at least 72000 all-access all-agents pageviews on 2026-12-10?",
    "Will the GitHub commits API list at least 77 default-branch commits on rust-lang/rust with committer date in "
    "[2026-12-10T00:00:00Z, 2026-12-11T00:00:00Z)?",
    "Will the USGS catalog count at least 17 earthquakes of magnitude 4.5 or more with event time in "
    "[2026-12-10T00:00:00Z, 2026-12-11T00:00:00Z)?",
    "Will the Open-Meteo archive daily maximum 2-metre temperature at 19.0760N, 72.8777E (Mumbai, Asia/Kolkata date "
    "2026-12-10) be at least 33.5 degrees Celsius?",
    "Will the Bitcoin mainnet chain add at least 134 blocks between 2026-12-10 00:00 GMT+2 and 2026-12-11 00:00 GMT+2, "
    "measured as the mempool.space block height at the end time minus the height at the start time?",
]


# ------------------------------------------------------------------ writing

def test_every_pool_question_becomes_one_short_arabic_sentence():
    for q in TODAY:
        ar = wording.pool_question_ar(q)
        assert ar.startswith("هل ") and ar.endswith("؟") and len(ar) <= 110, ar
        assert "…" not in ar and "Will" not in ar and "GMT" not in ar
    assert "مومباي" in wording.pool_question_ar(TODAY[3]) and "بيتكوين" in wording.pool_question_ar(TODAY[4])
    assert "ما بعرف أترجمها" in wording.pool_question_ar("Will it rain on Mars?")


def test_pool_message_is_arabic_one_item_per_line_with_clear_answers():
    rec = {"day": "2026-12-09", "answers": [
        {"question": TODAY[0], "answer": "no", "confidence": 0.82},
        {"question": TODAY[1], "answer": "yes", "confidence": 0.61},
        {"question": TODAY[2], "answer": "IDK", "confidence": None},
        {"question": TODAY[3], "skipped": "question is closed"}]}
    out = format_pool("ar", rec, 0.55)
    lines = out.splitlines()
    assert lines[0].startswith("مجمّع ") and "Will" not in out and "…" not in out and "→" not in out
    assert "لأ، متأكد 82%" in lines and "آه، متأكد 61%" in lines
    assert "ما بعرف: ثقتي تحت 55%" in lines and "ما بعرف: السؤال تسكّر" in lines
    for i in range(1, 5):                      # «N) question» on one line, the answer on the next
        k = next(j for j, l in enumerate(lines) if l.startswith(f"{i}) "))
        assert re.match(r"^(آه|لأ)، متأكد \d+%$|^ما بعرف: .+$", lines[k + 1])
    assert not re.search(r"[✅❌🤷•]", out)
    det = format_pool("ar", rec, 0.55, detail=1)
    assert "النص الأصلي: " + TODAY[0] in det                         # the English only with /pool N


def test_idk_always_says_why():
    assert wording.verdict("idk", None, 0.55) == "ما بعرف: ثقتي تحت 55%"
    assert wording.verdict("yes", 0.9, 0.55) == "آه، متأكد 90%"
    assert wording.verdict("no", 0.82, 0.55, lang="en") == "No, 82% sure"


def test_help_is_one_command_per_line_and_comfortable_on_a_phone():
    text = TEXT["ar"]["help_full"]
    assert "…" not in text and "·" not in text
    for line in text.splitlines():
        if not line.strip():
            continue
        assert len(line) <= 90, line
        if line.startswith("/"):
            assert ":" in line and len(re.findall(r"(?:^|\s)/[a-z_]+", line)) <= 2, line   # one command per line
        assert "/pool 3" in text and "/mizan_news" in text


def test_shorten_keeps_whole_sentences_and_never_adds_an_ellipsis():
    text = "الجملة الأولى قصيرة. الجملة التانية أطول شوي من الأولى. والتالتة كمان."
    out = wording.shorten(text, 50)
    assert out == "الجملة الأولى قصيرة." and "…" not in out
    long_one = "كلمة " * 60
    cut = wording.shorten(long_one, 40)
    assert len(cut) <= 41 and cut.endswith(".") and "…" not in cut
    assert wording.date_ar("2026-12-10", today=__import__("datetime").date(2026, 12, 9)) == "10 كانون الأول"


# ------------------------------------------------------------------ voice

@pytest.mark.parametrize("text,said,gone", [
    ("ثقتي 82%", "اتنين وثمانين بالمية", "%"),
    ("82.5%", "اتنين وثمانين ونص بالمية", "%"),
    ("عندي 72,000 زيارة", "اتنين وسبعين ألف", ","),
    ("حرارة 33.5 درجة", "ثلاثة وثلاثين ونص", "."),
    ("1,250,300", "مليون وميتين وخمسين ألف وتلتمية", "1"),
    ("شوف https://qants.fyi/pool هون", "شوف", "http"),
    ("اكتب /pool 3 لتشوف", "اكتب", "/pool"),
    ("السهم → فوق • تمام | خلص", "السهم", "→"),
    ("تمام 👍🔥 يلا", "تمام", "👍"),
    ("QANTS و Mizan و Bitcoin", "كوانتس و ميزان و بيتكوين", "QANTS"),
])
def test_speech_cleanup_numbers_symbols_links_commands_names(text, said, gone):
    out = prepare_for_speech(text)
    assert said in out and gone not in out, out


def test_dates_become_readable_and_long_text_gets_pauses():
    import datetime
    year = datetime.date.today().year
    out = prepare_for_speech(f"الموعد {year}-12-10 الساعة 21:00")
    assert "عشرة كانون الأول" in out and "الساعة تسعة المسا" in out and str(year) not in out
    out = speakable("أول بند\nتاني بند\nتالت بند")
    assert out.count(".") >= 2                                   # each line is its own sentence
    long = "، ".join(["هاي جملة طويلة شوي عن السوق"] * 12)
    assert prepare_for_speech(long).count(".") >= 2               # split instead of one breath
    assert "…" not in speakable("كلمة " * 400)


# ------------------------------------------------------------------ /voice_name samples and the saved choice

def test_voice_name_sends_a_sample_of_each_levantine_voice_and_remembers_the_choice(tmp_path, monkeypatch):
    monkeypatch.setenv("OTHMAN_DATA_DIR", str(tmp_path / "data"))
    from calibrated_assistant import telegram_bot
    from test_buttons import cb
    from test_telegram import OWNER, make_bot, upd
    made = []

    def fake_synth(text, dest, lang="ar", voice=None, **kw):
        made.append((voice, text))
        dest.write_bytes(b"OggS")
    monkeypatch.setattr(telegram_bot, "synthesize", fake_synth)
    bot, api, _ = make_bot(tmp_path)
    bot.handle_update(upd(1, OWNER, "/voice_name"))
    assert [v for v, _ in made] == list(LEVANTINE_VOICES.values())
    assert sum(1 for _, t in api.sent if str(t).startswith("<voice:")) == 6
    data = [b["callback_data"] for row in api.markups[-1]["inline_keyboard"] for b in row]
    assert data == [f"n|{k}" for k in LEVANTINE_VOICES]
    bot.handle_update(cb(2, OWNER, "n|laith"))
    assert "ليث" in api.texts()[-1] and bot.voice_name[OWNER["id"]] == LEVANTINE_VOICES["laith"]
    # a restart (a new bot on the same state folder) keeps the choice
    again = telegram_bot.TelegramBot(api, bot.owners, bot.assistant, bot.offsets, sleep=lambda s: None)
    assert again.voice_name.get(OWNER["id"]) == LEVANTINE_VOICES["laith"]


def test_voice_name_without_the_speech_service_still_offers_the_buttons(tmp_path, monkeypatch):
    monkeypatch.setenv("OTHMAN_DATA_DIR", str(tmp_path / "data"))
    from calibrated_assistant import telegram_bot
    from test_telegram import OWNER, make_bot, upd

    def down(*a, **k):
        raise RuntimeError("no network")
    monkeypatch.setattr(telegram_bot, "synthesize", down)
    bot, api, _ = make_bot(tmp_path)
    bot.handle_update(upd(1, OWNER, "/voice_name"))
    assert "مش متاحة" in api.texts()[-1] and api.markups[-1]["inline_keyboard"]
