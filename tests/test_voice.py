"""Speech-to-text and text-to-speech for the Telegram bot, no paid services."""
import json
from pathlib import Path

import httpx
import pytest

from calibrated_assistant.voice import (
    VOICE_AR, VoiceError, parse_voice_args, speakable, spoken_command, synthesize, transcribe,
)
from tests.test_telegram import OWNER, make_bot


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
def test_synthesize_writes_ogg_opus(tmp_path):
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
    def fake_transcribe(path, api_key=""):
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
    assert any("hello from othman" in t or "أهلا" in t or "«" in t for t in texts)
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
