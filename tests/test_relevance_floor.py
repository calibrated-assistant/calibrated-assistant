"""Fix 3: passages under 0.50 of the best match, or about another subject, never reach the answer."""
from __future__ import annotations

import json

from calibrated_assistant.books import Hit, grounded_answer
from calibrated_assistant.relevance import MIN_RELEVANCE, on_topic, relevant_hits

Q = "شو أسباب VOID بكود موقع ميزان؟"


def H(book, text, score, title="t"):
    return Hit(book, title, "p.1", text, score, 1, "file", "")


def test_threshold_is_half():
    assert MIN_RELEVANCE == 0.50


def test_weak_passage_from_another_topic_is_dropped():
    hits = [H("lesson", "أسباب VOID بكود ميزان: المصدر مش متاح.", 10.0),
            H("cook", "وصفة الكبة: موقع المطبخ وكود الفرن.", 4.5)]    # 0.45 of the top, other subject
    out = relevant_hits(Q, hits)
    assert [h.book_id for h in out] == ["lesson"]


def test_strong_but_off_topic_passage_is_dropped():
    hits = [H("lesson", "أسباب VOID بكود ميزان.", 10.0), H("poem", "قصيدة طويلة عن البحر والغيم.", 9.0)]
    assert [h.book_id for h in relevant_hits(Q, hits)] == ["lesson"]


def test_cross_lingual_hit_is_judged_by_score_only():
    en = H("en", "Mizan site code: VOID when the source page is unreachable.", 8.0)
    assert on_topic(Q, en)
    assert relevant_hits(Q, [H("ar", "أسباب VOID بكود ميزان.", 10.0), en])[1].book_id == "en"


def test_notes_and_library_are_compared_within_their_own_kind():
    hits = [H("book", "أسباب VOID بكود ميزان.", 30.0), H("note:1", "VOID يعني الجواب ملغي بكود ميزان.", 1.0)]
    assert {h.book_id for h in relevant_hits(Q, hits)} == {"book", "note:1"}


class M:
    def __init__(self):
        self.user = ""

    def complete_json(self, system, user, **kw):
        self.user = user
        return json.dumps({"answer": "المصدر مش متاح أو السؤال غامض.", "confidence": 0.8, "enough": True,
                           "citations": [{"book_id": "lesson", "locator": "p.1"}]})


def test_grounded_answer_never_sends_the_weak_passage_to_the_model():
    m = M()
    hits = [H("lesson", "أسباب VOID بكود ميزان: المصدر مش متاح.", 10.0),
            H("cook", "وصفة الكبة: موقع المطبخ وكود الفرن.", 4.5)]
    res = grounded_answer(m, Q, hits, lang="ar")
    assert "الكبة" not in m.user
    assert [h.book_id for h in res.hits] == ["lesson"]


def test_everything_off_topic_means_idk():
    res = grounded_answer(M(), Q, [H("poem", "قصيدة طويلة عن البحر والغيم.", 9.0)], lang="ar")
    assert res.idk
