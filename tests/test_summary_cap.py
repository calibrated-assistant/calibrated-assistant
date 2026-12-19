"""A structured or multi-source answer is a paraphrase: its confidence is capped at 75%."""
from __future__ import annotations

import json

from calibrated_assistant.books import SUMMARY_CAP, Hit, grounded_answer


class Model:
    def __init__(self, cites):
        self.cites = cites

    def complete_json(self, system, user, max_tokens=700, temperature=0):
        return json.dumps({"answer": "جواب", "confidence": 0.92, "enough": True,
                           "citations": [{"book_id": b, "locator": "§1"} for b in self.cites]})


HITS = [Hit("b1", "A", "§1", "a", 5.0, 1, "file"), Hit("b2", "B", "§1", "b", 4.0, 1, "file")]


def test_structured_request_is_capped():
    assert grounded_answer(Model(["b1"]), "اعملي سرد مرتب", HITS).confidence == SUMMARY_CAP


def test_two_sources_are_capped():
    assert grounded_answer(Model(["b1", "b2"]), "شو الفرق؟ جاوب", HITS).confidence <= SUMMARY_CAP


def test_single_source_fact_keeps_its_confidence():
    assert grounded_answer(Model(["b1"]), "شو معادلة النقاط؟", HITS).confidence == 0.92
