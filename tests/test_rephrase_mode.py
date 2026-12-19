"""Fix 7: «أعد بالقالب» / «أعد الجواب» re-writes the last library answer from the SAME excerpts, with no new search."""
from __future__ import annotations

import json

import pytest

from calibrated_assistant import retrieve
from calibrated_assistant.books import Hit
from calibrated_assistant.rephrase import AnswerMemory, is_redo, rephrase
from tests.test_books import lib
from tests.test_telegram import OWNER, FakeLlm, make_bot, upd

Q = "شو أسباب VOID بدرس كود موقع ميزان (2)؟"
LESSON = "أسباب VOID بكود موقع ميزان: السؤال غامض، المصدر مش متاح، الوقت خلص قبل الإرسال. " * 6


@pytest.mark.parametrize("text", ["أعد بالقالب", "أعد الجواب", "عيدلي الجواب بنقاط", "أعِد صياغة الجواب",
                                  "لو سمحت أعد كتابته بشكل أقصر", "اعد", "redo", "Rephrase that please",
                                  "answer again in the template"])
def test_redo_requests_are_detected(text):
    assert is_redo(text)


@pytest.mark.parametrize("text", ["أعدّ لي خطة للأسبوع", "شو أسباب VOID؟", "What are the reasons?",
                                  "أعد " + "كلام طويل كتير " * 20])
def test_other_messages_are_not_redo(text):
    assert not is_redo(text)


def test_memory_expires():
    t = [0.0]
    mem = AnswerMemory(max_age=60, clock=lambda: t[0])
    mem.put(1, "q", [Hit("b", "t", "#1", "x", 1.0, 1, "file", "")], "ar", "a")
    assert mem.get(1) is not None and mem.get(2) is None
    t[0] = 61
    assert mem.get(1) is None


class Lm(FakeLlm):
    def __init__(self):
        super().__init__(route={"kind": "chat", "lang": "ar", "statement": ""})
        self.answer_calls = []

    def complete_json(self, system, user, **kw):
        if "excerpts" in system.lower() and "answer" in system.lower():
            self.answer_calls.append(user)
            text = ("١. السؤال غامض\n٢. المصدر مش متاح\n٣. الوقت خلص" if "REWRITE REQUEST" in user
                    else "السؤال غامض، المصدر مش متاح، والوقت خلص.")
            return json.dumps({"answer": text, "confidence": 0.8, "enough": True, "citations": []})
        return super().complete_json(system, user, **kw)


def test_rephrase_uses_the_same_hits_and_the_previous_answer():
    m = Lm()
    hits = [Hit("b", "Lesson: x", "#1", LESSON, 9.0, 1, "file", "")]
    mem = AnswerMemory()
    mem.put("owner", Q, hits, "ar", "الجواب الأول")
    res = rephrase(m, mem.get("owner"), "أعد بالقالب")
    assert not res.idk and res.hits == hits
    assert "REWRITE REQUEST" in m.answer_calls[-1] and "الجواب الأول" in m.answer_calls[-1]


def test_telegram_redo_does_not_search_again(tmp_path, monkeypatch):
    L = lib(tmp_path)
    f = tmp_path / "lesson.md"
    f.write_text(LESSON)
    L.add(f, "lesson.md", title="Lesson: كود موقع ميزان (2)")
    m = Lm()
    bot, api, _ = make_bot(tmp_path, model=m)
    bot.library = L
    searches = []
    real = retrieve.search_knowledge
    monkeypatch.setattr(retrieve, "search_knowledge", lambda *a, **k: searches.append(a) or real(*a, **k))
    bot.handle_update(upd(1, OWNER, Q))
    assert len(searches) == 1 and len(m.answer_calls) == 1
    bot.handle_update(upd(2, OWNER, "أعد بالقالب"))
    assert len(searches) == 1                                 # no new search
    assert len(m.answer_calls) == 2 and "REWRITE REQUEST" in m.answer_calls[-1]
    assert LESSON.split(".")[0] in m.answer_calls[-1]          # the same excerpts went to the model
    assert "١. السؤال غامض" in api.texts()[-1]


def test_mcp_redo_reuses_the_last_source_answer(tmp_path, monkeypatch):
    from tests.test_mcp_server import make
    L = lib(tmp_path)
    f = tmp_path / "lesson.md"
    f.write_text(LESSON)
    L.add(f, "lesson.md", title="Lesson: كود موقع ميزان (2)")
    m = Lm()
    _, svc = make(model=m, library=L)
    first = svc.ask({"statement": Q})
    assert first["mode"] == "source" and not first["idk"]
    from calibrated_assistant import mcp_server
    monkeypatch.setattr(mcp_server, "search_knowledge", lambda *a, **k: pytest.fail("searched again"))
    again = svc.ask({"statement": "أعد بالقالب"})
    assert again["rephrased"] is True and again["searched"] is False
    assert again["question"] == Q and "١. السؤال غامض" in again["text"]
