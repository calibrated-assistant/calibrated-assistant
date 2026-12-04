"""Analysis and inspiration: citation hygiene, confidence caps, ideas-not-facts."""
import json

import pytest

from calibrated_assistant.books import Library
from calibrated_assistant.explore import (
    Analysis, analyze, clamp_conf, clamp_n, extract_urls, format_analysis, format_inspiration,
    inspire, parse_inspire_args,
)
from calibrated_assistant.models import StubModel
from calibrated_assistant.notes import Notes


class JsonFake:
    is_stub = False
    name = "fake-llm"

    def __init__(self, payload, *, store=None):
        self.payload = payload
        self.store = store if store is not None else []
        self.last_user = ""
        self.last_temperature = None

    def complete_json(self, system, user, max_tokens=800, temperature=0):
        self.last_user = user
        self.last_temperature = temperature
        self.store.append(system)
        return json.dumps(self.payload if not callable(self.payload) else self.payload())

    def answer(self, statement, context=""):
        from calibrated_assistant.models import Answer
        return Answer("idk", 0.5)


def test_clamp_and_args():
    assert clamp_conf(0.99) == (0.95, False)
    assert clamp_conf(0.4) == (0.4, True)
    assert clamp_conf("nope") == (0.5, True)
    assert clamp_n(99) == 10 and clamp_n(0) == 1 and clamp_n("x") == 5
    assert parse_inspire_args(["7", "أفكار", "للمبيعات"]) == (7, "أفكار للمبيعات")
    assert parse_inspire_args(["موضوع فقط"]) == (5, "موضوع فقط")


def test_extract_urls_keeps_allowlist_only():
    urls = extract_urls("see https://api.coingecko.com/api/v3/ping, and https://evil.example/x and https://qants.fyi/v1/x")
    assert urls == ["https://api.coingecko.com/api/v3/ping"]


def test_analysis_caps_confidence_marks_uncertain_and_drops_invented_citations(tmp_path):
    lib = Library(tmp_path / "books")
    lib.add_text("The Arboria Gazetteer", "Arboria's capital is Oakhaven, a highland city on the river Lynne. " * 4)
    book_id = lib.list()[0].id
    payload = {
        "points": [
            {"text": "Oakhaven is the capital of Arboria.", "confidence": 0.99,
             "source_kind": "local", "source_id": book_id, "locator": "§1"},
            {"text": "A made-up book says the moon is cheese.", "confidence": 0.4,
             "source_kind": "local", "source_id": "invented-book", "locator": "p.12"},
            {"text": "Reasoning about climate of highlands.", "confidence": 0.7,
             "source_kind": "reasoning", "source_id": "", "locator": ""},
        ],
        "conclusion": "Arboria's capital is Oakhaven.",
        "conclusion_confidence": 0.99,
        "open_questions": ["What is the population?"],
        "what_would_change": "A more recent official gazetteer.",
    }
    result = analyze(JsonFake(payload), "What do we know about Arboria?", library=lib, lang="en")
    assert result.points[0].confidence == 0.95 and result.points[0].source_kind == "local"
    assert "Arboria" in result.points[0].source and "invented-book" not in result.points[0].source
    invented = result.points[1]
    assert invented.source_kind == "reasoning" and invented.uncertain and invented.source == "reasoning only"
    assert "invented" not in invented.source.lower()
    assert result.conclusion_confidence == 0.95 and result.conclusion_uncertain is False
    text = format_analysis(result)
    assert "uncertain" in text and "reasoning only" in text and "Oakhaven" in text
    assert "What is the population?" in text and "official gazetteer" in text
    assert "invented-book" not in text


def test_analysis_arabic_marks_uncertain(tmp_path):
    payload = {
        "points": [{"text": "نقطة ضعيفة", "confidence": 0.5, "source_kind": "reasoning", "source_id": "", "locator": ""}],
        "conclusion": "خلاصة حذرة",
        "conclusion_confidence": 0.5,
        "open_questions": ["شو الدليل؟"],
        "what_would_change": "مصدر أوضح.",
    }
    result = analyze(JsonFake(payload), "حلّل موضوع الزراعة", lang="ar")
    text = format_analysis(result)
    assert "تحليل:" in text and "مش مؤكد" in text and "استدلال فقط" in text
    assert "شو الدليل؟" in text and "الخلاصة" in text


def test_inspire_is_labelled_ideas_not_facts_and_does_not_write_memory(tmp_path):
    notes = Notes(tmp_path / "notes.sqlite3")
    before = notes.count()
    lib = Library(tmp_path / "books")
    lib.add_text("The Arboria Gazetteer", "Arboria's capital is Oakhaven, a highland city on the river Lynne. " * 4)
    book_id = lib.list()[0].id
    payload = {
        "ideas": [
            {"text": "A walking tour of Oakhaven's river market.", "novelty": "fresh", "feasibility": "easy",
             "source_id": book_id, "locator": "§1"},
            {"text": "Invent a secret moon-base in Arboria.", "novelty": "bold", "feasibility": "hard",
             "source_id": "no-such-book", "locator": "p.99"},
        ]
    }
    fake = JsonFake(payload)
    result = inspire(fake, "Ideas for a trip to Oakhaven in Arboria", n=2, library=lib, notes=notes, lang="ar")
    assert notes.count() == before
    assert fake.last_temperature == 0.7
    text = format_inspiration(result)
    assert text.startswith("أفكار، مش حقائق")
    assert "ثقة" not in text and "confidence" not in text.lower() and "%" not in text
    assert "جريء" in text and "سهل" in text
    assert any(i.sparked_by and "Arboria" in i.sparked_by for i in result.ideas)
    assert result.ideas[1].sparked_by == ""  # invented spark dropped
    assert "no-such-book" not in text


def test_inspire_clamps_count_and_stub_is_honest():
    payload = {"ideas": [{"text": f"idea {i}", "novelty": "fresh", "feasibility": "medium"} for i in range(20)]}
    result = inspire(JsonFake(payload), "brainstorm widgets", n=99, lang="en")
    assert len(result.ideas) == 10
    text = format_inspiration(result)
    assert text.startswith("Ideas, not facts") and "not saved" in text
    stub = inspire(StubModel(), "brainstorm widgets", lang="en")
    assert "language model" in format_inspiration(stub)
    stub_ar = analyze(StubModel(), "حلّل السوق", lang="ar")
    assert "نموذج" in format_analysis(stub_ar)


def test_public_url_in_topic_is_fetchable_and_offlist_is_not():
    class FakeFetcher:
        def __init__(self):
            self.log = []
        def get(self, url):
            self.log.append({"ok": True, "url": url})
            return b'{"bitcoin": 1}'

    payload = {
        "points": [{"text": "The endpoint responded.", "confidence": 0.8, "source_kind": "public",
                    "source_id": "https://api.coingecko.com/api/v3/ping", "locator": "fetch"}],
        "conclusion": "Public data was read.",
        "conclusion_confidence": 0.8,
        "open_questions": [],
        "what_would_change": "",
    }
    topic = "Check https://api.coingecko.com/api/v3/ping for status"
    result = analyze(JsonFake(payload), topic, fetcher_factory=FakeFetcher, lang="en")
    assert result.points[0].source_kind == "public"
    assert "coingecko" in result.points[0].source
