"""Arabic first: an Arabic (or short/ambiguous) message always gets an Arabic Levantine reply on every path;
and the persona: understands messy typo'd messages on the fly, warm, decisive, calibrated, never impersonates anyone."""
import logging
from pathlib import Path

from calibrated_assistant import friend, tasks as tm
from calibrated_assistant.telegram_bot import Assistant, TelegramBot
from tests.test_friend import mk
from tests.test_retrieve import QUESTION, _seed
from tests.test_telegram import OWNER, FakeLlm, make_bot, upd

T300 = "خلال بسال عربي برود إنجليزي"          # his message: «ask in Arabic, you reply in English»
ENGLISH_REPLY = "Sure, go ahead and ask your question in Arabic and I will reply in English."
ARABIC_REPLY = "أكيد! اسألني بالعربي وبرد عليك بالعربي، وعد 👍"


class EnglishLlm(FakeLlm):
    """A model that misbehaves: it answers in English (and even routes with lang=en) unless told strictly to translate."""
    def __init__(self, **kw):
        super().__init__(route={"kind": "chat", "lang": "en", "statement": ""}, chat=ENGLISH_REPLY, **kw)
        self.systems = []

    def converse(self, system, messages, **kw):
        self.systems.append(system)
        if "Translate the text below" in messages[-1]["content"]:
            self.conversations.append(list(messages))
            return ARABIC_REPLY
        return super().converse(system, messages, **kw)


def _last(api):
    return api.texts()[-1]


# ---------------------------------------------------------------- detection

def test_only_a_full_english_sentence_is_english():
    for q in (T300, "ما هو AI agent؟", "شو MemGPT", "Ai", "ok", "😀", "ReAct", "AI agents", "hello", "شرحلي ReAct", "kifak ya zalame"):
        assert friend.detect_lang(q) == "ar", q
        assert friend.reply_lang(q, hint="en") == "ar", q            # a router/speech hint never flips it
    for q in ("what is MemGPT", "explain memory to me please", "Is the earth flat?", "tell me a joke"):
        assert friend.detect_lang(q) == "en", q
    assert friend.reply_lang("شو MemGPT", hint="en") == "ar"


def test_arabic_ratio_ignores_names_but_not_english_sentences():
    assert friend.is_mostly_arabic("الـ agent بيستعمل ReAct و MemGPT مع Toolformer")
    assert not friend.is_mostly_arabic(ENGLISH_REPLY)
    assert not friend.is_mostly_arabic("AI is technology that lets computers learn")
    assert friend.text_lang(ARABIC_REPLY) == "ar" and friend.text_lang(ENGLISH_REPLY) == "en" and friend.text_lang("") == "-"


def test_enforce_arabic_translates_once_then_falls_back_to_a_fixed_arabic_line():
    m = EnglishLlm()
    assert friend.enforce_arabic(m, ENGLISH_REPLY) == ARABIC_REPLY                      # translated by the model
    assert friend.enforce_arabic(m, ARABIC_REPLY) == ARABIC_REPLY                       # already Arabic: untouched
    assert friend.enforce_arabic(m, ENGLISH_REPLY, lang="en") == ENGLISH_REPLY          # a real English chat stays English
    stubborn = FakeLlm(chat=ENGLISH_REPLY)                                              # translation also comes out English
    assert friend.enforce_arabic(stubborn, ENGLISH_REPLY) == friend.ARABIC_FALLBACK
    assert friend.enforce_arabic(None, ENGLISH_REPLY) == friend.ARABIC_FALLBACK


# ---------------------------------------------------------------- every path

def test_his_message_gets_an_arabic_reply_even_when_router_says_en_and_model_answers_in_english(tmp_path):
    m = EnglishLlm()
    bot, api, _ = make_bot(tmp_path, model=m)
    bot.handle_update(upd(1, OWNER, T300))
    # translated to Arabic, and the confidence badge survives the translation (19 Dec 2026: it used to be dropped)
    assert _last(api) == ARABIC_REPLY + "\n\n⚖️ ثقة 50٪" and not friend.text_lang(_last(api)) == "en"
    assert "Arabic script" in m.systems[0]                       # the chat prompt itself demands Arabic first


def test_short_ambiguous_messages_get_arabic_replies(tmp_path):
    for i, q in enumerate(("Ai", "ok", "😀")):
        bot, api, _ = make_bot(tmp_path / str(i), model=EnglishLlm())
        bot.handle_update(upd(1, OWNER, q))
        assert friend.has_arabic(_last(api)), q


def test_a_full_english_sentence_may_get_an_english_reply(tmp_path):
    bot, api, _ = make_bot(tmp_path, model=EnglishLlm())
    bot.handle_update(upd(1, OWNER, "tell me a joke please"))
    assert _last(api) == ENGLISH_REPLY + "\n\n⚖️ Confidence 50%"   # every answer carries a number


def test_chitchat_and_more_button_are_enforced_too(tmp_path):
    bot, api, _ = make_bot(tmp_path, model=EnglishLlm())
    bot.handle_update(upd(1, OWNER, "مرحبا"))
    assert _last(api) == ARABIC_REPLY
    bot.handle_update(upd(2, OWNER, "ماذا تعرف"))               # meta path is Arabic by construction
    assert friend.is_mostly_arabic(_last(api))


def test_library_answer_in_english_is_translated(tmp_path):
    import json

    class M(EnglishLlm):
        def complete_json(self, system, user, **kw):
            if "Turn the user's question into English" in system:
                return json.dumps({"english": "MemGPT memory", "keywords": ["MemGPT", "memory"]})
            if "excerpts" in (system + user).lower() or "Answer the user's question" in system:
                return json.dumps({"answer": "MemGPT manages memory in tiers like an operating system does.",
                                   "confidence": 0.84, "enough": True, "citations": []})
            return json.dumps({"kind": "chat", "lang": "en", "statement": ""})

    bot, api, _ = make_bot(tmp_path, model=M())
    bot.library = _seed(tmp_path)
    bot.handle_update(upd(1, OWNER, QUESTION))
    assert friend.is_mostly_arabic(_last(api), friend.titles_to_allowed([b.title for b in bot.library.list()]))


def test_voice_is_transcribed_as_arabic_and_answered_in_arabic(tmp_path, monkeypatch):
    from calibrated_assistant import telegram_bot as tb
    bot, api, _ = make_bot(tmp_path, model=EnglishLlm())
    api.get_file = lambda file_id: {"file_path": "voice/x.ogg"}
    api.download_file = lambda path, dest, max_bytes=0: Path(dest).write_bytes(b"OggS") or 4
    seen = {}

    def fake_transcribe(path, api_key="", **kw):
        seen.update(kw)
        return "Ai", "en"                                        # whisper guessed English on a short clip

    monkeypatch.setattr(tb, "transcribe", fake_transcribe)
    monkeypatch.setenv("GROQ_API_KEY", "gsk_testkey_not_real_0000000000")
    monkeypatch.delenv("OTHMAN_VOICE_LANG", raising=False)
    bot.handle_update({"message": {"chat": {"id": 1, "type": "private"}, "from": OWNER,
                                   "voice": {"file_id": "A", "duration": 2, "file_size": 900}}})
    assert seen.get("language") == "ar"                          # Arabic is forced; no auto-detect into English
    assert any(ARABIC_REPLY in x for x in api.texts())


def test_task_results_are_arabic_too(tmp_path):
    bot, api, _ = make_bot(tmp_path, model=EnglishLlm())
    bot.tasks = tm.TaskStore(tmp_path / "t.sqlite3")
    t = bot.tasks.add("research", "what is calibration")
    bot.push_task_message(t, ENGLISH_REPLY, False)
    assert _last(api) == ARABIC_REPLY


def test_reply_language_is_logged_per_update_without_the_content(tmp_path, caplog):
    bot, api, _ = make_bot(tmp_path, model=EnglishLlm())
    with caplog.at_level(logging.INFO, logger="calibrated_assistant.telegram_bot"):
        bot.handle_update(upd(7, OWNER, T300))
    line = [r.getMessage() for r in caplog.records if "handled update=7" in r.getMessage()]
    assert line and "reply_lang=ar" in line[0]
    assert T300 not in caplog.text and ARABIC_REPLY not in caplog.text


# ---------------------------------------------------------------- persona

def test_persona_prompt_has_the_traits_and_the_guard_rails():
    s = friend.SIMPLE_SYSTEM
    for must in ("short punchy sentences", "bottom line", "next step", "UNDERSTAND ON THE FLY", "humor", "lift him up",
                 "never claim certainty", "ما بعرف أكيد، بس أحسن تخمين", "Do not imitate or mention any real person",
                 "no political opinions"):
        assert must in s.replace("give no political", "no political"), must
    assert "Trump" not in s and "ترامب" not in s and "ترنب" not in s


def test_a_typo_ridden_message_is_answered_not_questioned_and_no_task_is_made(tmp_path):
    m = EnglishLlm()
    m.chat_reply = "الـ agent هو برنامج بيفكر وبينفذ عنك. الخلاصة: شغّله على مهمة صغيرة اليوم 💪"
    bot, api, _ = mk(tmp_path)
    bot.assistant.model = m
    bot.handle_update(upd(1, OWNER, "شو ي زلمه هاد الاي ايجنت بسرعه"))
    assert _last(api) == m.chat_reply + "\n\n⚖️ ثقة 50٪" and bot.tasks.list() == []
    assert "?" not in _last(api) and "؟" not in _last(api)                # it answered, it did not ask back
    assert "do not ask clarifying questions" in m.systems[-1]
    assert m.conversations[-1][-1]["content"] == "شو ي زلمه هاد الاي ايجنت بسرعه"


def test_a_down_mood_gets_a_warm_short_reply_not_idk(tmp_path):
    m = EnglishLlm()
    m.chat_reply = "يا صاحبي، يوم صعب وبيعدّي. إنت أقوى من هيك 💪 خليك على الخطة، وخطوة صغيرة اليوم بتغيّر كتير."
    bot, api, _ = mk(tmp_path)
    bot.assistant.model = m
    bot.handle_update(upd(1, OWNER, "حاسس حالي تعبان وزهقان"))
    out = _last(api)
    assert out == m.chat_reply + "\n\n⚖️ ثقة 50٪" and "ما بعرف" not in out and len(out.splitlines()) <= 5
    assert "if the owner sounds down, lift him up" in m.systems[-1]
