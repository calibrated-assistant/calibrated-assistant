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
        self.temperatures = []

    def complete_json(self, system, user, max_tokens=800, temperature=0):
        self.last_user = user
        self.last_temperature = temperature
        self.temperatures.append(temperature)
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
    lib.add_text("The Arboria Gazetteer", "Arboria's capital is Oakhaven, a highland city on the river Lynne. " * 4,
                 source_kind="file")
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
    # the conclusion leans on reasoning-only points too, so it is capped by that weakest basis
    assert result.conclusion_confidence == 0.70 and result.conclusion_uncertain is False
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
    assert fake.temperatures[0] == 0.7   # creative pass; a later translation pass runs at 0
    text = format_inspiration(result)
    assert text.startswith("💡 أفكار لا حقائق") and "أفكار، مش حقائق" in text   # brief item 1: inspiration is tagged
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
    assert text.startswith("💡 أفكار لا حقائق\nIdeas, not facts") and "not saved" in text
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


class SeqFake(JsonFake):
    """Returns payloads in order (first the analysis, then the translation)."""

    def __init__(self, payloads):
        super().__init__(None)
        self.payloads = list(payloads)
        self.systems = []

    def complete_json(self, system, user, max_tokens=800, temperature=0):
        self.systems.append(system)
        self.last_user = user
        return json.dumps(self.payloads.pop(0) if len(self.payloads) > 1 else self.payloads[0])


ENGLISH_ANALYSIS = {
    "points": [{"text": "Chatbots can answer routine questions around the clock", "confidence": 0.88,
                "source_kind": "reasoning", "source_id": ""},
               {"text": "Demand forecasting helps small sellers stock the right products", "confidence": 0.85,
                "source_kind": "reasoning", "source_id": ""}],
    "conclusion": "AI offers many opportunities for small sales", "conclusion_confidence": 0.86,
    "open_questions": ["What is the real ROI?"], "what_would_change": "Case studies with numbers",
}
ARABIC_TRANSLATION = {
    "points": [{"text": "روبوتات المحادثة بتجاوب على الأسئلة الروتينية طول الوقت", "confidence": 0.99,
                "source_kind": "local", "source_id": "invented"},
               {"text": "توقّع الطلب بساعد البيّاع الصغير يخزّن البضاعة الصح", "confidence": 0.99,
                "source_kind": "reasoning", "source_id": ""}],
    "conclusion": "الذكاء الاصطناعي بفتح فرص كثيرة للمبيعات الصغيرة", "conclusion_confidence": 0.99,
    "open_questions": ["شو العائد الحقيقي؟"], "what_would_change": "دراسات حالة فيها أرقام",
}


def test_reasoning_only_points_are_capped_below_sourced_and_conclusion_by_weakest_basis(tmp_path):
    fake = JsonFake(ENGLISH_ANALYSIS)
    r = analyze(fake, "What are AI opportunities in small sales?")
    assert r.lang == "en"
    assert all(p.source_kind == "reasoning" and p.confidence <= 0.70 for p in r.points)
    assert r.conclusion_confidence <= 0.70
    assert all(not p.uncertain for p in r.points)          # 0.70 still above the 0.55 idk threshold
    assert "capped at 70%" in format_analysis(r)
    # a sourced point keeps the 0.95 global cap; one reasoning point still caps the conclusion
    lib = Library(tmp_path / "books")
    lib.add_text("Sales Notes", "Small shops that used demand forecasting cut unsold stock by a third. " * 4,
                 source_kind="file")
    bid = lib.list()[0].id
    mixed = {"points": [{"text": "Forecasting cut unsold stock", "confidence": 0.99, "source_kind": "local",
                         "source_id": bid, "locator": "§1"},
                        {"text": "Chatbots help", "confidence": 0.9, "source_kind": "reasoning", "source_id": ""}],
             "conclusion": "Worth trying", "conclusion_confidence": 0.99}
    r2 = analyze(JsonFake(mixed), "Does demand forecasting help small shops?", library=lib)
    assert r2.points[0].source_kind == "local" and r2.points[0].confidence == 0.95
    assert r2.points[1].confidence == 0.70 and r2.conclusion_confidence == 0.70
    only_sourced = dict(mixed, points=mixed["points"][:1])
    r3 = analyze(JsonFake(only_sourced), "Does demand forecasting help small shops?", library=lib)
    assert r3.conclusion_confidence == 0.95
    # no points at all: the conclusion is nothing but reasoning
    r4 = analyze(JsonFake({"points": [], "conclusion": "x y z", "conclusion_confidence": 0.9}), "topic here")
    assert r4.conclusion_confidence == 0.70


def test_arabic_question_gets_arabic_analysis_even_if_model_answers_in_english():
    fake = SeqFake([ENGLISH_ANALYSIS, ARABIC_TRANSLATION])
    r = analyze(fake, "شو فرص الذكاء الاصطناعي بالمبيعات الصغيرة؟")
    assert r.lang == "ar"
    assert "Arabic" in fake.systems[0]                      # the language rule is in the prompt
    assert len(fake.systems) == 2                           # one translation pass
    assert r.points[0].text.startswith("روبوتات") and r.conclusion.startswith("الذكاء")
    assert r.open_questions == ["شو العائد الحقيقي؟"] and r.what_would_change.startswith("دراسات")
    # the translation cannot smuggle in confidence or citations: originals are kept, then capped
    assert all(p.source_kind == "reasoning" and p.confidence <= 0.70 for p in r.points)
    assert r.conclusion_confidence <= 0.70
    out = format_analysis(r)
    assert "استدلال فقط" in out and "سقف ثقتها 70%" in out and "Chatbots" not in out


def test_arabic_answer_already_in_arabic_needs_no_translation():
    payload = dict(ARABIC_TRANSLATION, points=[dict(p, confidence=0.8, source_kind="reasoning", source_id="")
                                               for p in ARABIC_TRANSLATION["points"]])
    fake = SeqFake([payload])
    r = analyze(fake, "شو فرص الذكاء الاصطناعي بالمبيعات الصغيرة؟")
    assert len(fake.systems) == 1 and r.points[0].confidence == 0.70


def test_english_question_stays_english():
    fake = SeqFake([ENGLISH_ANALYSIS])
    r = analyze(fake, "What are AI opportunities in small sales?")
    assert len(fake.systems) == 1 and "English" in fake.systems[0] and r.points[0].text.startswith("Chatbots")


def test_inspire_answers_in_the_question_language():
    english = {"ideas": [{"text": "Post a weekly options recap", "novelty": "familiar", "feasibility": "easy"},
                         {"text": "Explain the Greeks with cooking", "novelty": "bold", "feasibility": "medium"}]}
    arabic = {"ideas": [{"text": "انشر ملخص أسبوعي لصفقات الخيارات", "novelty": "bold", "feasibility": "hard"},
                        {"text": "اشرح اليونانيات بأمثلة من الطبخ", "novelty": "bold", "feasibility": "medium"}]}
    fake = SeqFake([english, arabic])
    r = inspire(fake, "أفكار لمحتوى عن التداول بالخيارات", n=2)
    assert r.lang == "ar" and len(fake.systems) == 2
    assert r.ideas[0].text.startswith("انشر") and r.ideas[0].novelty == "familiar"   # tags kept from the original
    assert "Post" not in format_inspiration(r)
