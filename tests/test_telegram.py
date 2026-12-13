import json
import logging
import os
import stat

import httpx
import pytest

from calibrated_assistant.config import Config
from calibrated_assistant.mcp_client import ToolNotAllowed
from calibrated_assistant.memory import Memory
from calibrated_assistant import telegram_bot as tb
from calibrated_assistant.telegram_bot import (
    Assistant, OffsetStore, OwnerStore, RateLimiter, ReadOnlyMcp, TelegramApi, TelegramBot, TelegramError,
    extract_token, format_claim_reply, format_memory, format_passport, format_pool, heuristic_intent, scrub,
    split_message)

# a made-up token, built from pieces so no secret scanner mistakes it for a real one
FAKE_TOKEN = "123456789" + ":" + "AAFAKE" + "x" * 10 + "_-" + "y" * 20
OWNER = {"id": 111, "first_name": "Owner", "username": "owner_user", "is_bot": False}
STRANGER = {"id": 222, "first_name": "Eve", "username": "eve", "is_bot": False}


def upd(i, user, text, chat_type="private", chat_id=None):
    return {"update_id": i, "message": {"message_id": i, "from": user, "chat": {"id": chat_id or user["id"], "type": chat_type},
                                        "text": text}}


class FakeApi:
    def __init__(self, batches=()):
        self.sent, self.batches, self.polled, self.commands, self.typing = [], list(batches), [], None, 0
        self.markups, self.answered, self.command_sets = [], [], []

    def get_me(self):
        return {"username": "othman_calibrated_bot"}

    def get_updates(self, offset, timeout=25):
        self.polled.append(offset)
        if not self.batches:
            raise StopIteration
        b = self.batches.pop(0)
        if isinstance(b, Exception):
            raise b
        return b

    def send_message(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text))
        self.markups.append(reply_markup)

    def answer_callback(self, callback_id, text=""):
        self.answered.append(callback_id)

    def send_typing(self, chat_id):
        self.typing += 1

    def send_recording(self, chat_id):
        self.typing += 1

    def send_voice(self, chat_id, path, caption=""):
        self.sent.append((chat_id, f"<voice:{path}>"))

    def set_commands(self, commands, language_code=None):
        self.commands = commands
        self.command_sets.append((language_code, commands))

    def texts(self):
        return [t for _, t in self.sent]


class FakeLlm:
    """A model with the chat helpers: complete_json routes, converse chats."""
    is_stub = False
    name = "fake-llm"

    def __init__(self, route=None, chat="أهلين، هاي Othman وأنا هون معك", first=("yes", 0.9)):
        self.route, self.chat_reply, self.first = route, chat, first
        self.routed, self.conversations = [], []

    def complete_json(self, system, user, **kw):
        self.routed.append(user)
        return json.dumps(self.route) if not isinstance(self.route, str) else self.route

    def converse(self, system, messages, **kw):
        self.conversations.append(list(messages))
        return self.chat_reply

    def answer(self, statement, context=""):
        from calibrated_assistant.models import Answer
        return Answer(self.first[0], self.first[1], rationale="because reasons")

    def critique(self, statement, first, flags):
        return first


class FakeMcp:
    calls = []

    def __init__(self, pool=None, passport=None):
        self._pool = pool or {"day": "2026-12-05", "questions": []}
        self._passport = passport or {}

    def initialize(self):
        return {}

    def call_tool(self, name, arguments=None, **kw):
        FakeMcp.calls.append(name)
        return self._pool if name == "mizan_pool" else self._passport

    def close(self):
        pass


def make_bot(tmp_path, *, model=None, mcp=None, owner=True, memory=None, clock=None, batches=()):
    cfg = Config(use_memory=False, critique=False)
    owners = OwnerStore(tmp_path / "cfg" / "owner.json")
    if owner:
        owners.pair(OWNER)
    model = model or FakeLlm(route={"kind": "chat", "lang": "en", "statement": ""})
    mcp = mcp or FakeMcp()
    assistant = Assistant(cfg, model, memory, mcp_factory=lambda: mcp)
    api = FakeApi(batches)
    kw = {"clock": clock} if clock else {}
    bot = TelegramBot(api, owners, assistant, OffsetStore(tmp_path / "state" / "off.json"), sleep=lambda s: None, **kw)
    return bot, api, model


# ------------------------------------------------------------------ token and secrets

def test_extract_token_from_a_pasted_botfather_message():
    raw = ("Done! Congratulations on your new bot. You will find it at t.me/othman_calibrated_bot. Use this token to "
           f"access the HTTP API:\n{FAKE_TOKEN}\nKeep your token secure and store it safely. " * 1)
    assert extract_token(raw) == FAKE_TOKEN
    assert extract_token(raw + "\n" + FAKE_TOKEN) == FAKE_TOKEN        # the same token twice is still one token


def test_extract_token_refuses_zero_or_several():
    with pytest.raises(tb.TokenError):
        extract_token("no token here")
    with pytest.raises(tb.TokenError):
        extract_token(None)
    other = "987654321" + ":" + "B" * 35
    with pytest.raises(tb.TokenError) as e:
        extract_token(f"{FAKE_TOKEN} {other}")
    assert FAKE_TOKEN not in str(e.value) and other not in str(e.value)


def test_scrub_and_log_filter_mask_token_shaped_strings(caplog):
    assert FAKE_TOKEN not in scrub(f"x {FAKE_TOKEN} y")
    assert "mzk_" not in scrub("key mzk_abcdef123456")
    log = logging.getLogger("tgtest")
    rec = log.makeRecord("tgtest", logging.ERROR, __file__, 1, f"boom {FAKE_TOKEN}", (), None)
    try:
        raise ValueError(f"inside {FAKE_TOKEN}")
    except ValueError:
        import sys
        rec2 = log.makeRecord("tgtest", logging.ERROR, __file__, 1, "with trace", (), sys.exc_info())
    f = tb.RedactingFilter()
    assert f.filter(rec) and FAKE_TOKEN not in rec.getMessage()
    assert f.filter(rec2) and FAKE_TOKEN not in rec2.exc_text


def test_api_errors_never_contain_the_token():
    def boom(request):
        raise httpx.ConnectError(f"cannot reach {request.url}")
    api = TelegramApi(FAKE_TOKEN, transport=httpx.MockTransport(boom))
    with pytest.raises(TelegramError) as e:
        api.get_me()
    assert FAKE_TOKEN not in str(e.value) and FAKE_TOKEN not in repr(e.value.__cause__)
    api2 = TelegramApi(FAKE_TOKEN, transport=httpx.MockTransport(
        lambda r: httpx.Response(401, json={"ok": False, "description": f"Unauthorized {FAKE_TOKEN}"})))
    with pytest.raises(TelegramError) as e2:
        api2.get_me()
    assert FAKE_TOKEN not in str(e2.value) and e2.value.status == 401
    assert FAKE_TOKEN not in repr(api2)


def test_api_posts_to_the_bot_url_and_returns_result():
    seen = {}

    def handler(request):
        seen["path"], seen["body"] = request.url.path, json.loads(request.content)
        return httpx.Response(200, json={"ok": True, "result": [{"update_id": 5}]})
    api = TelegramApi(FAKE_TOKEN, transport=httpx.MockTransport(handler))
    assert api.get_updates(7, timeout=0) == [{"update_id": 5}]
    assert seen["path"] == f"/bot{FAKE_TOKEN}/getUpdates"
    assert seen["body"]["offset"] == 7 and seen["body"]["allowed_updates"] == ["message", "callback_query"]


def test_api_429_carries_retry_after():
    api = TelegramApi(FAKE_TOKEN, transport=httpx.MockTransport(
        lambda r: httpx.Response(429, json={"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 3}})))
    with pytest.raises(TelegramError) as e:
        api.get_me()
    assert e.value.retry_after == 3.0


# ------------------------------------------------------------------ read-only

def test_read_only_mcp_exposes_only_the_three_read_tools():
    inner = FakeMcp()
    mcp = ReadOnlyMcp(inner)
    for bad in ("mizan_check", "mizan_try", "mizan_issue_key", "get_agent"):
        with pytest.raises(ToolNotAllowed):
            mcp.call_tool(bad, {})
    assert mcp.call_tool("mizan_pool") is not None
    assert tb.READ_ONLY_TOOLS == {"mizan_pool", "mizan_get_passport", "mizan_status"}


def test_pool_command_is_a_dry_run_that_only_reads(tmp_path):
    FakeMcp.calls = []
    pool = {"day": "2026-12-05", "questions": [
        {"question_id": "q1", "question": "Will something happen?", "status": "open",
         "resolution_url": "https://example.com/nope", "resolution_rule": "x"}]}
    bot, api, _ = make_bot(tmp_path, mcp=FakeMcp(pool=pool))
    bot.handle_update(upd(1, OWNER, "/pool"))
    assert set(FakeMcp.calls) == {"mizan_pool"}
    out = api.texts()[-1]
    # the list is Arabic only (the English original appears only with /pool N); unreadable source -> IDK
    assert "Will something happen?" not in out and "ما بعرف" in out
    bot.handle_update(upd(2, OWNER, "/pool 1"))
    assert "النص الأصلي: Will something happen?" in api.texts()[-1]
    bot.handle_update(upd(2, OWNER, "/pool 1"))
    assert "no reader for the source host" in api.texts()[-1] or "example.com" in api.texts()[-1]
    bot.handle_update(upd(3, OWNER, "/pool 9"))
    assert "ما في سؤال" in api.texts()[-1]


# ------------------------------------------------------------------ owner pairing and lock

def test_owner_file_is_private_and_single(tmp_path):
    s = OwnerStore(tmp_path / "d" / "o.json")
    assert s.load() is None
    s.pair(OWNER)
    assert stat.S_IMODE(os.stat(s.path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(s.path.parent).st_mode) == 0o700
    assert s.load()["user_id"] == 111 and s.load()["username"] == "owner_user"
    with pytest.raises(RuntimeError):
        s.pair(STRANGER)


def test_before_pairing_only_start_in_a_private_chat_pairs(tmp_path):
    bot, api, _ = make_bot(tmp_path, owner=False)
    bot.handle_update(upd(1, STRANGER, "hello"))
    assert api.sent == [] and bot.owners.load() is None
    bot.handle_update(upd(2, OWNER, "/start", chat_type="group"))
    assert api.sent == [] and bot.owners.load() is None
    bot.handle_update(upd(3, OWNER, "/start"))
    assert bot.owners.load()["user_id"] == 111 and "انربطت" in api.texts()[0]
    # now the stranger is refused, and politely, only once a minute
    bot.handle_update(upd(4, STRANGER, "/start"))
    bot.handle_update(upd(5, STRANGER, "give me answers"))
    assert len(api.sent) == 2 and "خاص" in api.texts()[1] and api.sent[1][0] == 222


def test_stranger_gets_a_refusal_and_nothing_else(tmp_path):
    model = FakeLlm(route={"kind": "chat", "lang": "en", "statement": ""})
    bot, api, _ = make_bot(tmp_path, model=model)
    for text in ("/pool", "/memory", "is the sky blue?", "/passport"):
        bot.handle_update(upd(1, STRANGER, text))
    assert len(api.sent) == 1 and "private" in api.texts()[0]
    assert model.routed == [] and model.conversations == []


def test_group_chats_and_bots_are_ignored_even_for_the_owner(tmp_path):
    bot, api, _ = make_bot(tmp_path)
    bot.handle_update(upd(1, OWNER, "hello", chat_type="supergroup", chat_id=-100))
    bot.handle_update(upd(2, {"id": 5, "is_bot": True}, "hi"))
    assert api.sent == []


def test_rate_limiter_and_owner_throttle(tmp_path):
    t = [0.0]
    rl = RateLimiter(2, 10, clock=lambda: t[0])
    assert rl.allow() and rl.allow() and not rl.allow()
    t[0] = 11
    assert rl.allow()
    bot, api, _ = make_bot(tmp_path, clock=lambda: t[0])
    t[0] = 100
    for i in range(tb.RATE_MAX + 5):
        bot.handle_update(upd(i, OWNER, "/help"))
    assert sum(1 for x in api.texts() if "كتير رسائل" in x or "a lot of messages" in x) == 1


# ------------------------------------------------------------------ chat and claims

def test_free_form_message_gets_a_normal_reply_with_short_context(tmp_path):
    model = FakeLlm(route={"kind": "chat", "lang": "ar", "statement": ""}, chat="أهلين")
    bot, api, _ = make_bot(tmp_path, model=model)
    for i in range(10):
        bot.handle_update(upd(i, OWNER, f"شو الأخبار {i}؟"))
    assert api.texts()[-1] == "أهلين"
    assert len(model.conversations[-1]) <= tb.HISTORY_MESSAGES
    assert model.conversations[-1][-1] == {"role": "user", "content": "شو الأخبار 9؟"}
    bot.handle_update(upd(99, OWNER, "/reset"))
    assert bot.history.get(111) is None


def test_long_input_is_cut_and_flagged(tmp_path):
    model = FakeLlm(route={"kind": "chat", "lang": "en", "statement": ""})
    bot, api, _ = make_bot(tmp_path, model=model)
    bot.handle_update(upd(1, OWNER, "tell me about this long thing " * 200))
    assert len(model.conversations[0][-1]["content"]) == tb.MAX_INPUT_CHARS
    assert "first 1500 characters" in api.texts()[-1]


def test_claim_gets_answer_confidence_and_evidence(tmp_path):
    model = FakeLlm(route={"kind": "claim", "lang": "en", "statement": "Venus is hotter than Mercury."}, first=("yes", 0.9))
    bot, api, _ = make_bot(tmp_path, model=model)
    bot.handle_update(upd(1, OWNER, "is Venus hotter than mercury?"))
    out = api.texts()[-1]
    assert out.splitlines()[0] == "Yes · 80% confidence"                # verdict + confidence NUMBER, from the code
    assert "أهلين، هاي Othman وأنا هون معك" in out                       # the model only words the reason
    asked = model.conversations[-1][-1]["content"]
    assert "because reasons" in asked and "Yes" not in asked           # the verdict never goes through the model
    assert "first answer" not in out and "How I got there" not in out


def test_claim_below_threshold_says_ma_baaref_in_arabic(tmp_path):
    model = FakeLlm(route={"kind": "claim", "lang": "ar", "statement": "X will happen tomorrow."}, first=("yes", 0.52))
    bot, api, _ = make_bot(tmp_path, model=model)
    bot.handle_update(upd(1, OWNER, "هل رح يصير X بكرة؟"))
    out = api.texts()[-1]
    assert out.startswith("ما بعرف") and "ثقة 50٪" in out and "الجواب:" not in out and "غالباً" not in out


def test_classifier_falls_back_to_heuristics_when_the_router_breaks(tmp_path):
    model = FakeLlm(route="not json at all")
    a = Assistant(Config(use_memory=False), model, None, mcp_factory=FakeMcp)
    assert a.classify("Is the earth flat?").kind == "claim"
    assert a.classify("هل القمر أكبر من الأرض؟").kind == "claim"
    assert a.classify("tell me a joke").kind == "chat"
    assert heuristic_intent("اشرحلي البلوكتشين").lang == "ar"


def test_stub_model_without_chat_helpers_still_answers_commands_and_chat(tmp_path):
    from calibrated_assistant.models import StubModel
    bot, api, _ = make_bot(tmp_path, model=StubModel())
    bot.handle_update(upd(1, OWNER, "tell me a joke"))
    assert "language model" in api.texts()[-1]
    bot.handle_update(upd(2, OWNER, "/commands"))
    assert "/pool" in api.texts()[-1]


# ------------------------------------------------------------------ passport, memory, formatting

def test_passport_and_memory_commands(tmp_path):
    passport = {"current_version": "0.2.0", "current": {"status": "no record yet",
                "overall": {"submitted": 5, "resolved": 0, "min_for_rated": 50}}}
    mem = Memory(":memory:")
    mem.record(source="t", statement="s", category="science", answer="yes", confidence=0.9, p_true=0.9, truth=True, method="model")
    bot, api, _ = make_bot(tmp_path, mcp=FakeMcp(passport=passport), memory=mem)
    bot.handle_update(upd(1, OWNER, "/passport"))
    assert "https://qants.fyi/passport/calibrated-assistant" in api.texts()[-1] and "0.2.0" in api.texts()[-1]
    bot.handle_update(upd(2, OWNER, "/calibration"))      # /memory now shows facts; calibration moved (stage 1)
    assert "1 إجابة محسومة" in api.texts()[-1] and "science" in api.texts()[-1]
    assert "الذاكرة لسا فاضية" in format_memory("ar", Memory(":memory:").stats(None), [])
    assert "passport" in format_passport("en", {}).lower()


def test_split_message_respects_the_limit():
    parts = split_message("a" * 10000, 3800)
    assert all(len(p) <= 3800 for p in parts) and "".join(parts) == "a" * 10000
    assert split_message("") == ["…"]


def test_format_pool_lists_questions_with_numbers():
    rec = {"day": "d", "answers": [
        {"question": "Q one", "answer": "no", "confidence": 0.95, "p_yes": 0.01, "evidence": "ev", "trace": ["t1"], "fetch_log": [{"url": "https://api.coingecko.com/x"}]},
        {"question": "Q two", "answer": "IDK", "confidence": None}]}
    out = format_pool("en", rec, 0.55)
    assert "1) Q one" in out and "No, 95% sure" in out and "2) Q two" in out and "I don't know" in out
    det = format_pool("en", rec, 0.55, detail=1)
    assert "My P(yes): 1%" in det and "api.coingecko.com" in det


# ------------------------------------------------------------------ the loop

def test_loop_handles_updates_saves_offset_and_survives_api_errors(tmp_path):
    bot, api, _ = make_bot(tmp_path, batches=[
        TelegramError("getUpdates", 429, "slow down", retry_after=2),
        [upd(10, OWNER, "/help"), upd(11, OWNER, "/help")],
    ])
    slept = []
    bot.sleep = slept.append
    try:
        bot.run()
    except StopIteration:
        pass
    assert slept == [2] and bot.offsets.load() == 12
    assert api.polled[-1] == 12 and len(api.sent) == 2


def test_unpaired_start_drains_old_updates_so_an_old_start_cannot_pair(tmp_path):
    api_batches = [[upd(5, STRANGER, "/start")],       # waiting at Telegram before the bot started
                   [upd(6, OWNER, "/start")]]
    bot, api, _ = make_bot(tmp_path, owner=False, batches=api_batches)
    try:
        bot.run()
    except StopIteration:
        pass
    assert bot.owners.load()["user_id"] == 111          # the stranger's old /start was skipped, not paired
    assert api.polled[0] == -1 and api.polled[1] == 6


def test_handler_error_gives_a_polite_message_and_no_token(tmp_path, caplog):
    class Boom(FakeLlm):
        def complete_json(self, *a, **k):
            raise RuntimeError("kaboom")
        def converse(self, *a, **k):
            raise RuntimeError("kaboom")
    bot, api, _ = make_bot(tmp_path, model=Boom())
    with caplog.at_level(logging.INFO):
        bot.handle_update(upd(1, OWNER, "tell me a joke"))
    assert "Something went wrong" in api.texts()[-1] and FAKE_TOKEN not in caplog.text


def test_cli_telegram_without_a_token_exits_cleanly(monkeypatch, capsys):
    monkeypatch.delenv("OTHMAN_TELEGRAM_BOT_TOKEN", raising=False)
    from calibrated_assistant.cli import main
    assert main(["telegram"]) == 2
    err = capsys.readouterr().err
    assert "exactly one bot token" in err


def test_the_module_never_names_a_write_tool_in_code(tmp_path):
    # the only places the write tools may appear are comments/docstrings; the wrapper has them absent by construction
    import re
    src = open(tb.__file__).read()
    code_calls = re.findall(r"call_tool\(\s*[\"'](\w+)[\"']", src)
    assert set(code_calls) <= tb.READ_ONLY_TOOLS


# ------------------------------------------------------------------ analyze / inspire

def test_help_lists_analyze_and_inspire(tmp_path):
    bot, api, _ = make_bot(tmp_path)
    bot.handle_update(upd(1, OWNER, "/commands"))
    out = api.texts()[-1]
    assert "/analyze" in out and "/inspire" in out


def test_analyze_and_inspire_commands_reply_in_arabic_and_do_not_save_facts(tmp_path):
    class M(FakeLlm):
        def complete_json(self, system, user, **kw):
            if "FRESH IDEAS" in system or "fresh ideas" in system.lower():
                return json.dumps({"ideas": [
                    {"text": "جولة على ضفة النهر", "novelty": "fresh", "feasibility": "easy"}]})
            if "key analytical points" in system or "Break the user's topic" in system:
                return json.dumps({
                    "points": [{"text": "السوق كبر بسرعة", "confidence": 0.7,
                                "source_kind": "reasoning", "source_id": "", "locator": ""}],
                    "conclusion": "في فرص، بس الدليل محدود",
                    "conclusion_confidence": 0.6,
                    "open_questions": ["وين الأرقام؟"],
                    "what_would_change": "تقرير سنوي موثوق",
                })
            return json.dumps(self.route or {"kind": "chat", "lang": "ar", "statement": ""})

    bot, api, _ = make_bot(tmp_path, model=M())
    bot.handle_update(upd(1, OWNER, "/analyze"))
    assert "ابعتلي الموضوع" in api.texts()[-1]          # a bare command now asks for the topic (Dec 2026)
    bot.handle_update(upd(2, OWNER, "/analyze سوق الذكاء الاصطناعي"))
    out = api.texts()[-1]
    assert "تحليل:" in out and "السوق كبر بسرعة" in out and "الثقة:" in out
    assert "استدلال فقط" in out and "وين الأرقام؟" in out
    bot.handle_update(upd(3, OWNER, "/inspire 2 أفكار لرحلة"))
    insp = api.texts()[-1]
    assert insp.startswith("💡 أفكار لا حقائق\nأفكار، مش حقائق") and "جولة على ضفة النهر" in insp
    assert "ثقة" not in insp and "%" not in insp
    bot.handle_update(upd(4, OWNER, "/inspire"))
    assert "عن شو بدك أفكار" in api.texts()[-1]


def test_analyze_english_and_http_read_tools_include_them(tmp_path):
    # language follows the command's topic
    class M(FakeLlm):
        def complete_json(self, system, user, **kw):
            return json.dumps({
                "points": [{"text": "Demand is rising.", "confidence": 0.8, "source_kind": "reasoning"}],
                "conclusion": "Cautiously optimistic.",
                "conclusion_confidence": 0.8,
                "open_questions": [],
                "what_would_change": "A slump in orders.",
            })
    bot, api, _ = make_bot(tmp_path, model=M())
    bot.handle_update(upd(1, OWNER, "/analyse the local market"))
    assert "Analysis:" in api.texts()[-1] and "confidence:" in api.texts()[-1]
    from calibrated_assistant.mcp_server import visible_tools
    http_names = {t["name"] for t in visible_tools(False)}
    assert {"othman_analyze", "othman_inspire"} <= http_names


def test_every_telegram_call_has_a_hard_timeout_and_getupdates_disables_keepalive():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"username": "othman_calibrated_bot"} if request.url.path.endswith("getMe") else []})

    api = TelegramApi(FAKE_TOKEN, transport=httpx.MockTransport(handler))
    api.get_me()
    api.get_updates(None, timeout=25)
    # the getUpdates request asked Telegram to long-poll at most 25s, and used Connection: close
    poll = [r for r in seen if r.url.path.endswith("getUpdates")][0]
    assert json.loads(poll.content)["timeout"] == 25
    assert poll.headers.get("Connection", "").lower() == "close"
    # the Timeout helper used for every call always caps connect
    to = tb._http_timeout(35)
    assert to.connect == 10.0 and to.read == 35.0


def test_timeout_or_connection_error_rebuilds_the_http_client():
    n = {"i": 0}

    def handler(request):
        n["i"] += 1
        if n["i"] == 1:
            raise httpx.ReadTimeout("idle")
        return httpx.Response(200, json={"ok": True, "result": {"ok": True}})

    api = TelegramApi(FAKE_TOKEN, transport=httpx.MockTransport(handler))
    first = api._http
    with pytest.raises(TelegramError) as e:
        api.get_me()
    assert "ReadTimeout" in str(e.value) and api.rebuilds == 1 and api._http is not first
    # a later call uses the new client
    assert api.get_me() == {"ok": True}


def test_watchdog_rebuilds_after_90s_and_exits_after_3_minutes(tmp_path):
    clock = [0.0]
    bot, api, _ = make_bot(tmp_path, batches=[
        TelegramError("getUpdates", None, "ReadTimeout"),
        TelegramError("getUpdates", None, "ReadTimeout"),
        TelegramError("getUpdates", None, "ReadTimeout"),
    ], clock=lambda: clock[0])
    slept = []

    def sleep(s):
        slept.append(s)
        clock[0] += s

    bot.sleep = sleep
    # FakeApi has no rebuild; give it one
    api.rebuilds = 0
    api.rebuild = lambda: setattr(api, "rebuilds", api.rebuilds + 1)
    # first failure at t=0, retry sleeps backoff starting at 5s? retry_after is None, status is None -> backoff 1 then 2…
    # jump the clock past 90s on the second loop so the watchdog rebuilds, then past 180s to exit
    # Drive it: start, first get_updates raises (t=0), sleep 1, t=1; we need last_ok to age.
    # After first failure last_ok is still 0. Set clock to 91 before the next iteration.
    original_get = api.get_updates
    calls = {"n": 0}

    def gated(offset, timeout=25):
        calls["n"] += 1
        if calls["n"] == 2:
            clock[0] = 91
        elif calls["n"] == 3:
            clock[0] = 181
        return original_get(offset, timeout)

    api.get_updates = gated
    with pytest.raises(SystemExit) as e:
        bot.run()
    assert e.value.code == 2
    assert api.rebuilds >= 1


def test_handled_message_is_logged_without_content(tmp_path, caplog):
    bot, api, _ = make_bot(tmp_path)
    with caplog.at_level("INFO", logger="calibrated_assistant.telegram_bot"):
        bot.handle_update(upd(42, OWNER, "secret token ghp_shouldneverappearXXXX"))
        bot2, _, _ = make_bot(tmp_path / "b")
        bot2.handle_update({"update_id": 43, "message": {"chat": {"id": 1, "type": "private"}, "from": OWNER,
                                                         "voice": {"file_id": "AAA", "duration": 200}}})
    joined = " ".join(r.getMessage() for r in caplog.records)
    assert "update=42" in joined and "type=text" in joined and "ms=" in joined
    assert "update=43" in joined and "type=voice" in joined
    assert "secret token" not in joined and "ghp_" not in joined and "AAA" not in joined
