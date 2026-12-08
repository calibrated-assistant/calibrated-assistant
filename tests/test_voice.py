"""Speech-to-text and text-to-speech for the Telegram bot, no paid services."""
import json
from pathlib import Path

import httpx
import pytest

from calibrated_assistant.voice import (
    VOICE_AR, VoiceError, parse_voice_args, speakable, spoken_command, synthesize, transcribe,
)
from tests.test_telegram import OWNER, make_bot

_TTS_HOST = "https://speech.platform.bing.com/"
_tts_state: dict = {}


def _tts_reachable() -> bool:
    """edge-tts needs Microsoft's speech service. Probe it once; a network-restricted box (CI, a sandboxed
    workspace) gets a skip instead of a false failure. On the owner's PC the real synthesis test still runs."""
    if "ok" not in _tts_state:
        try:
            httpx.get(_TTS_HOST, timeout=5)
            _tts_state["ok"] = True
        except httpx.HTTPError:
            _tts_state["ok"] = False
    return _tts_state["ok"]


@pytest.fixture
def tts_online():
    if not _tts_reachable():
        pytest.skip("the edge-tts speech service is not reachable from this machine (network)")


def test_speakable_says_confidence_naturally_and_drops_tables_and_sources():
    ar = speakable(
        "تحليل: فرص الذكاء\n\n"
        "1) الدردشات بتزيد المبيعات\n   الثقة: 70%\n   المصدر: استدلال فقط\n\n"
        "الخلاصة (60%): في فرص واعدة\n\n"
        "أسئلة مفتوحة:\n• شو العائد؟\n\n"
        "ملاحظة: النقاط اللي مصدرها «استدلال فقط» سقف ثقتها 70%.\n"
        "| ورقة | أجزاء |\n|---|---|\n| ReAct | 111 |\n"
    )
    assert "ثقتي حوالي سبعين بالمية" in ar
    assert "استدلال فقط" not in ar and "أسئلة مفتوحة" not in ar and "ReAct" not in ar
    assert "|" not in ar
    en = speakable("Conclusion (82%): it works.\nconfidence: 82%\nsource: reasoning only", lang="en")
    assert "my confidence is about 82 percent" in en
    assert "reasoning only" not in en


def test_spoken_commands_map_arabic_and_english():
    assert spoken_command("حلّل فرص الذكاء الاصطناعي") == "/analyze فرص الذكاء الاصطناعي"
    assert spoken_command("inspire 5 أفكار للتداول") == "/inspire 5 أفكار للتداول"
    assert spoken_command("شغّل الصوت") == "/voice on"
    assert spoken_command("slash help") == "/help"
    assert spoken_command("/books") == "/books"
    assert spoken_command("شو فرص الذكاء الاصطناعي؟") is None
    assert parse_voice_args(["on"]) == "on" and parse_voice_args(["off"]) == "off"
    assert parse_voice_args([]) is None


class WhisperFake:
    def __init__(self, payload, status=200):
        self.payload, self.status, self.requests = payload, status, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert "Bearer " in request.headers.get("Authorization", "")
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"message": "nope"}})
        return httpx.Response(200, json=self.payload)


def test_transcribe_posts_to_groq_whisper_and_auto_detects(tmp_path):
    audio = tmp_path / "note.ogg"
    audio.write_bytes(b"OggS\x00fake")
    fake = WhisperFake({"text": "شو فرص الذكاء الاصطناعي؟", "language": "ar"})
    text, lang = transcribe(audio, api_key="gsk_testkey_not_real_0000000000",
                            transport=httpx.MockTransport(fake))
    assert text.startswith("شو فرص") and lang == "ar"
    req = fake.requests[0]
    assert req.url.path.endswith("/audio/transcriptions")
    # multipart body contains the model and no forced language field value we can easily parse;
    # the file was attached and Authorization was checked above.
    assert b"whisper-large-v3-turbo" in req.content or b"whisper-large-v3" in req.content


def test_transcribe_rejects_long_audio_and_http_errors(tmp_path, monkeypatch):
    audio = tmp_path / "long.ogg"
    audio.write_bytes(b"OggS\x00fake")
    import calibrated_assistant.voice as v
    monkeypatch.setattr(v, "_duration_seconds", lambda p: 200.0)
    with pytest.raises(VoiceError, match="too_long"):
        transcribe(audio, api_key="gsk_testkey_not_real_0000000000")
    monkeypatch.setattr(v, "_duration_seconds", lambda p: 3.0)
    fake = WhisperFake({}, status=401)
    with pytest.raises(VoiceError, match="http:401"):
        transcribe(audio, api_key="gsk_testkey_not_real_0000000000", transport=httpx.MockTransport(fake))


@pytest.mark.skipif(not Path("/usr/bin/ffmpeg").exists(), reason="ffmpeg is required to wrap Opus")
def test_synthesize_writes_ogg_opus(tmp_path, tts_online):
    dest = tmp_path / "reply.ogg"
    synthesize("أهلين، أنا عثمان. ثقتي حوالي سبعين بالمية.", dest, lang="ar", voice=VOICE_AR)
    assert dest.is_file() and dest.stat().st_size > 500
    # ogg magic
    assert dest.read_bytes()[:4] == b"OggS"


def test_voice_note_is_transcribed_and_answered_with_text_and_voice(tmp_path, monkeypatch):
    from calibrated_assistant import telegram_bot as tb
    from calibrated_assistant.voice import VoiceError

    bot, api, _ = make_bot(tmp_path, model=None)  # default FakeLlm chats
    # pretend download + transcribe
    def fake_get_file(file_id):
        return {"file_path": "voice/x.ogg"}
    def fake_download(path, dest, max_bytes=0):
        Path(dest).write_bytes(b"OggS")
        return 4
    api.get_file = fake_get_file
    api.download_file = fake_download
    spoken = []
    def fake_transcribe(path, api_key="", **kw):
        return "أهلا عثمان", "ar"
    def fake_synth(text, dest, lang="ar", voice=None):
        Path(dest).write_bytes(b"OggSvoice")
        spoken.append(text)
        return Path(dest)
    monkeypatch.setattr(tb, "transcribe", fake_transcribe)
    monkeypatch.setattr(tb, "synthesize", fake_synth)
    monkeypatch.setenv("GROQ_API_KEY", "gsk_testkey_not_real_0000000000")
    bot.handle_update({"message": {"chat": {"id": 1, "type": "private"}, "from": OWNER,
                                   "voice": {"file_id": "AAA", "duration": 3, "file_size": 1000}}})
    texts = api.texts()
    # text reply is present, and a voice note was sent
    assert any("أهلين، هاي Othman وأنا هون معك" in t or "أهلا" in t or "«" in t for t in texts)
    assert any(t.startswith("<voice:") for t in texts)
    assert spoken  # TTS was asked to speak the reply, not the transcript only


def test_typed_message_has_no_voice_until_toggle_is_on(tmp_path, monkeypatch):
    from calibrated_assistant import telegram_bot as tb
    bot, api, _ = make_bot(tmp_path)
    called = []
    monkeypatch.setattr(tb, "synthesize", lambda *a, **k: called.append(1) or (_ for _ in ()).throw(RuntimeError("no")))
    bot.handle_update({"message": {"chat": {"id": 1, "type": "private"}, "from": OWNER, "text": "مرحبا"}})
    assert called == [] and all(not t.startswith("<voice:") for t in api.texts())
    bot.handle_update({"message": {"chat": {"id": 1, "type": "private"}, "from": OWNER, "text": "/voice on"}})
    assert any("بصوت" in t or "voice note" in t.lower() or "شغ" in t for t in api.texts())
    bot.handle_update({"message": {"chat": {"id": 1, "type": "private"}, "from": OWNER, "text": "مرحبا"}})
    assert called  # now we try to speak


def test_too_long_voice_is_refused_without_calling_whisper(tmp_path, monkeypatch):
    from calibrated_assistant import telegram_bot as tb
    bot, api, _ = make_bot(tmp_path)
    called = []
    monkeypatch.setattr(tb, "transcribe", lambda *a, **k: called.append(1) or ("x", "ar"))
    bot.handle_update({"message": {"chat": {"id": 1, "type": "private"}, "from": OWNER,
                                   "voice": {"file_id": "AAA", "duration": 181, "file_size": 100}}})
    assert called == [] and any("دقيقتين" in t or "two minutes" in t for t in api.texts())


def test_non_owner_voice_is_refused(tmp_path):
    bot, api, _ = make_bot(tmp_path)
    stranger = {"id": 999, "username": "nope", "first_name": "X"}
    bot.handle_update({"message": {"chat": {"id": 9, "type": "private"}, "from": stranger,
                                   "voice": {"file_id": "AAA", "duration": 2}}})
    assert any("خاص" in t or "private" in t for t in api.texts())


# ---------- Arabic voice: always Arabic, colloquial, configurable

def test_arabic_requests_never_get_an_english_voice(monkeypatch):
    from calibrated_assistant.voice import LEVANTINE_VOICES, VOICE_EN, pick_voice
    monkeypatch.delenv("OTHMAN_TTS_VOICE", raising=False)
    assert pick_voice("ar") == "ar-JO-TaimNeural"
    assert pick_voice("ar", "laith") == "ar-SY-LaithNeural"
    assert pick_voice("ar", "en-US-AndrewNeural") != VOICE_EN       # an English name is not accepted for Arabic
    monkeypatch.setenv("OTHMAN_TTS_VOICE", "taim")
    assert pick_voice("ar") == "ar-JO-TaimNeural"
    assert pick_voice("en") == VOICE_EN
    assert set(LEVANTINE_VOICES) >= {"taim", "laith", "rami", "sana", "amany", "layla"}


def test_spoken_version_is_short_levantine_without_symbols():
    from calibrated_assistant.voice import spoken_version

    class Rewriter:
        def complete_json(self, system, user, **kw):
            assert "Levantine" in system
            return json.dumps({"spoken": "ميم جي بي تي بيشتغل زي نظام تشغيل. ثقتي 92%، حسب ورقة MemGPT."})

    out = spoken_version(Rewriter(), "MemGPT is ...\n\nثقتي: 92%\nالمصدر:\n• MemGPT (2310.08560) — §1 #1", "ar")
    assert "اتنين وتسعين بالمية" in out
    assert not any(ch in out for ch in "%•§#")


def test_spoken_version_never_reads_english_for_an_arabic_question():
    from calibrated_assistant.voice import spoken_version

    class Broken:
        def complete_json(self, *a, **k):
            raise RuntimeError("down")

    out = spoken_version(Broken(), "I don't know. I couldn't find a sufficient answer in the book.", "ar")
    assert not any(c.isascii() and c.isalpha() for c in out)
    ar_idk = spoken_version(None, "ما بعرف. ما لقيت إجابة كافية بهاد الكتاب.", "ar")
    assert ar_idk.startswith("ما بعرف")


def test_voice_name_command_and_arabic_voice_used(tmp_path, monkeypatch):
    from calibrated_assistant import telegram_bot as tb
    monkeypatch.setenv("OTHMAN_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(tb, "synthesize", lambda text, dest, lang="ar", voice=None, **k: Path(dest).write_bytes(b"OggS"))
    bot, api, _ = make_bot(tmp_path)
    bot.handle_update({"message": {"chat": {"id": OWNER["id"], "type": "private"}, "from": OWNER, "text": "/voice_name"}})
    # Dec 2026: /voice_name plays a sample of each voice, then offers one button per voice
    assert "n|rami" in [b["callback_data"] for row in api.markups[-1]["inline_keyboard"] for b in row]
    bot.handle_update({"message": {"chat": {"id": OWNER["id"], "type": "private"}, "from": OWNER, "text": "/voice_name laith"}})
    assert "ar-SY-LaithNeural" in api.texts()[-1]
    used = []
    monkeypatch.setattr(tb, "synthesize", lambda text, dest, lang="ar", voice=None, **k:
                        used.append(voice) or Path(dest).write_bytes(b"OggS"))
    bot._speak_reply(OWNER["id"], "I don't know.", "ar")
    assert used == ["ar-SY-LaithNeural"]


def test_chat_persona_asks_for_friendly_colloquial_arabic():
    from calibrated_assistant.telegram_bot import CHAT_SYSTEM
    assert "colloquial" in CHAT_SYSTEM and "not stiff formal MSA" in CHAT_SYSTEM


def test_spoken_confidence_always_matches_the_reply():
    from calibrated_assistant.voice import spoken_version

    class WrongNumber:
        def complete_json(self, *a, **k):
            return json.dumps({"spoken": "ميم جي بي تي بيدير الذاكرة بطبقات. ثقتي تسعة وعشرين بالمية."})

    out = spoken_version(WrongNumber(), "MemGPT ...\n\nثقتي: 92%", "ar")
    assert "اتنين وتسعين بالمية" in out and "تسعة وعشرين" not in out


def test_speech_text_strips_noise_and_speaks_numbers_times_and_names():
    from calibrated_assistant.voice import prepare_for_speech, speakable
    out = speakable("شوف https://example.com 👍 الجواب (استنتاج) الساعة 21:00 و MemGPT على 3 مهام، ثقتي 92%")
    assert "http" not in out and "example" not in out and "👍" not in out and "استنتاج" not in out
    assert "الساعة الساعة" not in out
    assert "تسعة المسا" in out
    assert "مِم جي بي تي" in out
    assert "مَهامّ" in out
    assert "اتنين وتسعين" in out
    assert speakable("نلتقي 3:30") == "نلتقي الساعة ثلاثة ونص" or "ثلاثة ونص" in speakable("نلتقي 3:30")
    # a long clause gets a pause, but not inside «اتنين وتسعين»
    long = prepare_for_speech("ثقتي حوالي اتنين وتسعين بالمية وبعدين منكمّل الطريق وناخد خطوة جديدة اليوم بعد ما نراجع الخطة كاملة.")
    assert "اتنين وتسعين" in long
    assert "الطريق، وناخد" in long or "الطريق وناخد" in long  # pause may land on the later «و»


@pytest.mark.skipif(not Path("/usr/bin/ffmpeg").exists(), reason="ffmpeg is required to wrap Opus")
def test_synthesize_is_48k_mono_opus_and_uses_the_default_taim_voice(tmp_path, tts_online):
    import json, subprocess
    from calibrated_assistant.voice import VOICE_AR, synthesize
    dest = tmp_path / "reply.ogg"
    synthesize("أهلين، أنا عثمان. ثقتي حوالي سبعين بالمية.", dest, lang="ar")
    assert dest.is_file() and dest.read_bytes()[:4] == b"OggS"
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a:0",
         "-show_entries", "stream=codec_name,sample_rate,channels", "-of", "json", str(dest)],
        check=True, capture_output=True, text=True)
    info = json.loads(probe.stdout)["streams"][0]
    assert info["codec_name"] == "opus" and info["sample_rate"] == "48000" and info["channels"] == 1
    assert VOICE_AR == "ar-JO-TaimNeural"
