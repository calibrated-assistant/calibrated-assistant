"""«Talk to him like a friend»: one mode, short Levantine replies, no headers or debug lines, tasks only on request."""
import json
import time

from calibrated_assistant import friend, ui
from calibrated_assistant import tasks as tm
from calibrated_assistant.books import Library
from calibrated_assistant.notes import Notes
from calibrated_assistant.telegram_bot import THINK_TEXT, TEXT
from tests.test_retrieve import _seed
from tests.test_tasks import worker_for
from tests.test_telegram import OWNER, FakeLlm, make_bot, upd

BAD = ("first answer", "@ 0.", "source=model", "الدليل", "كيف وصلت", "How I got there", "Evidence:", "ثقتي:", "المصدر:", "#t")


def mk(tmp_path, **kw):
    bot, api, model = make_bot(tmp_path, model=FakeLlm(route={"kind": "chat", "lang": "ar", "statement": ""}, **kw))
    bot.tasks = tm.TaskStore(tmp_path / "tasks.sqlite3")
    return bot, api, model


def test_meta_questions_are_recognised_but_topic_questions_are_not():
    for q in ("تكلم عن معرفتك", "ماذا تعرف", "شو بتعرف؟", "احكيلي عن معرفتك", "مين انت", "من أنت؟", "شو بتقدر تعمل",
              "what do you know?", "who are you"):
        assert friend.is_meta(q), q
    for q in ("شو بتعرف عن ReAct؟", "ماذا تعرف عن الذاكرة", "هل الأرض كروية؟", "شو رأيك بالأسهم"):
        assert not friend.is_meta(q), q


def test_chitchat_is_recognised():
    for q in ("مرحبا، علان بحكي", "مرحبا", "شكراً", "كيفك؟", "هلا والله", "hello", "تمام"):
        assert friend.is_chitchat(q), q
    for q in ("هل مرحبا كلمة عربية؟", "شو الفرق بين ReAct و Toolformer؟"):
        assert not friend.is_chitchat(q), q


def test_meta_question_gets_a_warm_summary_of_the_library(tmp_path):
    bot, api, model = mk(tmp_path)
    bot.library = _seed(tmp_path)
    bot.notes = Notes(tmp_path / "notes.sqlite3")
    bot.notes.add("MemGPT pages memory between a context window and storage.", topic="MemGPT", origin="test") \
        if hasattr(bot.notes, "add") else None
    bot.handle_update(upd(1, OWNER, "ماذا تعرف"))
    out = api.texts()[-1]
    assert "1 مصدر" in out and "معلومة" in out and "جرّب اسألني" in out
    assert "QANTS" in out and "ميزان" in out and "كلها عن" not in out   # a real self-introduction, not a library blurb
    assert out.count("\n1)") == 1 and "2)" in out and "3)" in out          # three example questions
    assert not any(b in out for b in BAD)                                   # «ما بعرف» is part of the identity line now
    assert model.routed == []                                              # no router, no task


def test_chitchat_gets_a_natural_reply_without_routing_or_idk(tmp_path):
    bot, api, model = mk(tmp_path)
    bot.handle_update(upd(1, OWNER, "مرحبا، علان بحكي"))
    assert api.texts()[-1] == "أهلين، هاي Othman وأنا هون معك"
    assert model.routed == [] and bot.tasks.list() == []
    assert model.conversations[-1][-1]["content"] == "مرحبا، علان بحكي"


def test_normal_questions_never_become_tasks_or_deep_mode(tmp_path):
    bot, api, _ = mk(tmp_path)
    for i, q in enumerate(("قارن بين ReAct و Toolformer", "شو أحسن طريقة أبني فيها وكيل بيتعلم من أخطائه؟",
                           "اشرحلي البلوكتشين بسرعة"), 1):
        bot.handle_update(upd(i, OWNER, q))
    assert bot.tasks.list() == []
    assert all("بفكر" not in x for x in api.texts())


def test_explicit_requests_still_make_tasks_and_the_ack_is_one_short_line(tmp_path):
    bot, api, _ = mk(tmp_path)
    bot.handle_update(upd(1, OWNER, "ذكّرني بعد ساعة أشرب مي"))
    assert bot.tasks.list(limit=1)[0].kind == "reminder"
    assert "#" not in api.texts()[-1] and len(api.texts()[-1]) < 80
    bot.handle_update(upd(2, OWNER, "/think قارن بين ReAct و Toolformer"))
    assert api.texts()[-1] == THINK_TEXT["ar"]["ack_deep"]


def test_claim_reply_is_human_with_one_phrase_and_no_debug_lines(tmp_path):
    thought = {"final": {"answer": "yes", "confidence": 0.9, "trace": ["first answer: idk @ 0.50 (source=model)"]},
               "first": {"answer": "yes", "confidence": 0.9, "rationale": "because reasons"}, "first_source": "model"}
    out = friend.friendly_claim(None, "الأرض أكبر من القمر", thought, "ar")       # no model: the plain template
    assert out.startswith("صح · ثقة 90٪") and not any(b in out for b in BAD)
    idk = {"final": {"answer": "idk", "confidence": None}, "first": {"answer": "yes", "confidence": 0.52, "rationale": "x"}}
    assert friend.friendly_claim(None, "x", idk, "ar").startswith("ما بعرف (بميل إنو صح) · ثقة 50٪")
    mid = {"final": {"answer": "no", "confidence": 0.7}, "first": {"rationale": ""}}
    assert friend.friendly_claim(None, "x", mid, "ar").startswith("غلط · ثقة 70٪")


def test_confidence_phrase_only_one_short_phrase():
    assert friend.conf_phrase(0.95) == "ثقة 95٪"
    assert friend.conf_phrase(0.7) == "ثقة 70٪"
    assert friend.conf_phrase(0.4) == "ما بعرف · ثقة 50٪"
    assert friend.conf_phrase(0.9, "idk") == "ما بعرف · ثقة 50٪"


def test_source_line_is_one_short_line_without_arxiv_ids():
    assert friend.source_line(["MemGPT (2310.08560)", "MemGPT (2310.08560)", "ReAct (2210.03629)", "Toolformer"]) == \
        "من: MemGPT، ReAct وغيرها"
    assert friend.clean_title("Gorilla (2305.15334)") == "Gorilla"


def test_long_answers_are_shortened(tmp_path):
    long = "جملة طويلة جداً. " * 60
    out = friend.shorten(None, long)
    assert len(out) <= 335
    assert friend.shorten(None, "قصير") == "قصير"
    class M:
        def converse(self, system, messages, **kw):
            return "سطر واحد قصير."
    assert friend.shorten(M(), long) == "سطر واحد قصير."


def test_the_system_prompt_forbids_headers_debug_and_model_talk():
    s = friend.SIMPLE_SYSTEM
    assert "2 to 5 short lines" in s and "never answer those with «ما بعرف»" in s.replace("\n", " ") or "never answer" in s
    assert "Never mention which language model" in s


def test_slow_note_is_one_short_line_and_the_apology_is_short():
    assert TEXT["ar"]["working"] == "بفكر فيها وبرجعلك 🤔" and "\n" not in TEXT["ar"]["working"]
    assert len(TEXT["ar"]["late"]) < 40


def test_task_result_is_just_the_answer_no_headers_no_progress_chatter(tmp_path):
    w, store, sent = worker_for(tmp_path)
    t = store.add("research", "قارن بين ReAct و Toolformer", lang="ar", params={"topic": "قارن بين ReAct و Toolformer"})
    assert w.tick() is True
    texts = [x[1] for x in sent]
    assert len(texts) == 1                                          # no «لسا شغّال» progress messages
    assert texts[0] == store.get(t.id).result and "#" not in texts[0].split("\n")[0]
    assert not texts[0].startswith("📌")


def test_simple_keyboard_is_announced_once_with_the_arabic_menu(tmp_path):
    bot, api, _ = mk(tmp_path)
    bot.announce = True
    bot._announce_keyboard()
    bot._announce_keyboard()
    kb = [m for m in api.markups if m == ui.MAIN_KEYBOARD]
    assert len(kb) == 1                                            # once, even if called again (marker file)
    assert api.command_sets[0][1] == ui.COMMANDS_AR and api.command_sets[1][0] == "en"


def test_nothing_is_lost_while_the_box_sleeps_the_update_waits_and_one_apology_is_sent(tmp_path):
    bot, api, _ = mk(tmp_path)
    bot.threaded = True
    for i in (1, 2):
        u = upd(i, OWNER, "مرحبا كيفك")
        u["message"]["date"] = int(time.time()) - 1200             # sent 20 minutes ago, read on wake
        bot.handle_update(u)
    sorry = [x for x in api.texts() if "كنت نايم" in x]
    answers = [x for x in api.texts() if x == "أهلين، هاي Othman وأنا هون معك"]
    assert len(sorry) == 1 and len(answers) == 2                    # every message answered, one apology


def test_update_read_right_after_a_pause_is_not_lost_when_the_lease_lapsed_a_moment_ago(tmp_path, monkeypatch):
    from calibrated_assistant import telegram_bot as tb
    from tests.test_lease import FakeLease
    monkeypatch.setattr(tb, "LEADER_WAIT", 0.4)
    bot, api, _ = mk(tmp_path)
    bot.threaded = True
    bot.lease = FakeLease(leader=False)
    import threading
    t = threading.Thread(target=bot._handler_loop, daemon=True)
    bot._inbox.put(upd(5, OWNER, "مرحبا كيفك"))
    t.start()
    time.sleep(0.1)
    bot.lease.leader = True                                      # the lease thread renewed it
    deadline = time.time() + 3
    while time.time() < deadline and not api.texts():
        time.sleep(0.02)
    assert api.texts() == ["أهلين، هاي Othman وأنا هون معك"] and bot.offsets.load() == 6
    # and when it never becomes leader, the update is left for the leader: the offset does NOT move
    bot.lease.leader = False
    bot._inbox.put(upd(9, OWNER, "مرحبا"))
    time.sleep(0.8)
    assert bot.offsets.load() == 6 and len(api.texts()) == 1
    bot._inbox.put(None)


def test_self_introduction_describes_the_library_honestly():
    """«عرّفني عن حالك»: identity (QANTS, Mizan, calibration, «ما بعرف»), and lessons are not counted as papers."""
    class B:
        def __init__(self, t):
            self.title = t

    class L:
        def list(self):
            return [B(t) for t in ("ReAct: Synergizing Reasoning and Acting", "Toolformer: Language Models", "MemGPT",
                                   "Voyager", "Lesson: قواعد ميزان", "Lesson: QANTS Engineering Map",
                                   "00 — فهرس مكتبة عثمان")]

    class N:
        def list(self, limit=0):
            return [1, 2]

    class M:                                   # the old code asked the model to finish «كلها عن»; it must not be used
        def converse(self, *a, **k):
            raise AssertionError("about_me must not call the model")

    assert friend.is_meta("عرفني عن حالك") and friend.is_meta("عرّفني عن حالك")
    out = friend.about_me(L(), N(), M(), "ar")
    assert "المساعد المعايَر لمشروع QANTS وميزان" in out and "«ما بعرف»" in out
    assert "7 مصدر" in out and "4 ورقة ودليل" in out and "2 دروس" in out and "1 فهرس" in out
    assert "2 معلومة محفوظة" in out and "كلها عن" not in out and "7 ورقة بحث" not in out
    assert not out.rstrip().endswith("أنا عثمان")
    en = friend.about_me(L(), N(), M(), "en")
    assert "QANTS" in en and "Mizan" in en and "2 lessons" in en
    empty = friend.about_me(None, None, None, "ar")
    assert "QANTS" in empty and "ميزان" in empty
