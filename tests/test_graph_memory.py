"""Linking memory (30 Dec 2026): entities, dated facts with sources, events, changes, timelines, links."""
import json

import pytest

from calibrated_assistant.graph_memory import (CLAIM_CAP, EVIDENCE, EXTRACT_SCHEMA, GraphMemory, render_changes,
                                               render_path, render_timeline)


@pytest.fixture
def g(tmp_path):
    m = GraphMemory(tmp_path / "graph.sqlite3")
    yield m
    m.close()


def test_aliases_point_to_one_entity_and_arabic_spelling_is_normalised(g):
    a = g.entity("Malaz Madani", "person", aliases=("ملاذ مدني", "ملاذ"))
    assert g.find("malaz madani") == a == g.find("ملاذ") == g.find("مَلاذ")


def test_a_single_valued_fact_is_closed_not_erased(g):
    g.add_fact("QANTS", "handle", value="@arabia092", valid_from="2026-01-01", source="profile", kind=EVIDENCE,
               confidence=0.9)
    g.add_fact("QANTS", "handle", value="@QANTS_Options", valid_from="2026-11-01", source="profile", kind=EVIDENCE,
               confidence=0.9)
    hist = g.history("QANTS", "handle")
    assert [(f.value, f.valid_to) for f in hist] == [("@arabia092", "2026-11-01"), ("@QANTS_Options", None)]
    assert [f.value for f in g.as_of("QANTS", "2026-06-01")] == ["@arabia092"]
    assert [f.value for f in g.current("QANTS")] == ["@QANTS_Options"]


def test_an_older_value_arriving_late_does_not_overwrite_the_newer_one(g):
    g.add_fact("Mizan", "status", value="v1.1 live", valid_from="2026-12-15", source="check 15/12")
    g.add_fact("Mizan", "status", value="v1.0", valid_from="2026-12-01", source="old mail")
    assert [f.value for f in g.current("Mizan")] == ["v1.1 live"]
    assert [(f.value, f.valid_to) for f in g.history("Mizan", "status")][0] == ("v1.0", "2026-12-15")


def test_claims_are_capped_and_every_fact_needs_a_source_and_a_date(g):
    fid = g.add_fact("Martin", "works_on", "AGIQ Books", valid_from="2026-12-20", source="his mail", confidence=0.99)
    assert g.current("Martin")[0].confidence == CLAIM_CAP and fid
    with pytest.raises(ValueError):
        g.add_fact("Martin", "works_on", "AGIQ", valid_from="2026-12-20", source=" ")
    with pytest.raises(ValueError):
        g.add_fact("Martin", "works_on", "AGIQ", valid_from="yesterday", source="x")


def test_changes_since_lists_new_and_ended_facts(g):
    g.add_fact("Mizan", "status", value="0 external agents", valid_from="2026-12-11", source="report 11/12")
    g.add_fact("Mizan", "status", value="1 external agent", valid_from="2026-12-20", source="report 20/12")
    ch = g.changes_since("2026-12-15", "Mizan")
    assert [(w, f.value) for w, f in ch] == [("ended", "0 external agents"), ("new", "1 external agent")]
    assert "اللي تغيّر من 2026-12-15" in render_changes(ch, "2026-12-15")


def test_connect_finds_the_chain_through_facts_and_shared_events(g):
    g.add_fact("Martin", "works_at", "AGIQ Books", valid_from="2026-12-20", source="mail 20/12")
    g.add_event("AGIQ call", "2026-12-28", [("Martin", "guest"), ("Allan", "host")], source="calendar")
    g.add_fact("Allan", "founder_of", "QANTS", valid_from="2020-01-01", source="profile", kind=EVIDENCE)
    path = g.connect("AGIQ Books", "QANTS")
    assert [p[0] for p in path] == ["AGIQ Books", "Martin", "Allan"] and path[-1][2] == "QANTS"
    assert "AGIQ call (2026-12-28)" in path[1][1]
    assert "الربط بين" in render_path("AGIQ Books", "QANTS", path)
    assert g.connect("AGIQ Books", "Nobody") is None


def test_timeline_orders_events_and_fact_changes(g):
    g.add_event("AGIQ call", "2026-12-28", [("Martin", "guest")], source="calendar")
    g.add_fact("Martin", "status", value="invited", valid_from="2026-12-24", source="mail")
    g.add_fact("Martin", "status", value="met", valid_from="2026-12-28", source="calendar")
    items = g.timeline("Martin")
    assert [(d, w) for d, w, _ in items] == [("2026-12-24", "start"), ("2026-12-28", "event"),
                                             ("2026-12-28", "end"), ("2026-12-28", "start")]
    assert "📌 AGIQ call" in render_timeline("Martin", items)


def test_schema_is_strict_ready():
    def walk(s):
        if s.get("type") == "object":
            assert s["additionalProperties"] is False and set(s["required"]) == set(s["properties"])
            for v in s["properties"].values():
                walk(v)
        if s.get("type") == "array":
            walk(s["items"])
    walk(EXTRACT_SCHEMA)


class FakeModel:
    def __init__(self, out, strict=True):
        self.out, self.strict, self.calls = out, strict, []

    def complete_json(self, system, user, **kw):
        if not self.strict and "schema" in kw:
            raise TypeError("unexpected keyword 'schema'")
        self.calls.append((system, user, kw))
        return json.dumps(self.out)


EXTRACTED = {
    "entities": [{"name": "Martin", "kind": "person", "aliases": []}],
    "facts": [{"subject": "Martin", "relation": "works_at", "object": "AGIQ Books", "value": "", "date": "",
               "confidence": 0.9},
              {"subject": "", "relation": "x", "object": "", "value": "", "date": "", "confidence": 0.5}],
    "events": [{"title": "AGIQ call", "date": "2026-12-28", "confidence": 0.8,
                "entities": [{"name": "Martin", "role": "guest"}]}],
}


def test_extract_uses_the_strict_schema_stores_with_source_and_rejects_bad_items(g):
    m = FakeModel(EXTRACTED)
    out = g.extract("Martin from AGIQ Books, call on 28 Dec.", m, source="mail 24/12", day="2026-12-24")
    assert out["facts"] == 1 and out["events"] == 1 and len(out["rejected"]) == 1
    assert m.calls[0][2]["schema"] is EXTRACT_SCHEMA
    f = g.current("Martin")[0]
    assert (f.object, f.valid_from, f.source, f.confidence) == ("AGIQ Books", "2026-12-24", "mail 24/12", CLAIM_CAP)


def test_extract_works_with_a_model_without_schema_support(g):
    out = g.extract("x", FakeModel(EXTRACTED, strict=False), source="note", day="2026-12-24")
    assert out["facts"] == 1


def test_dates_and_pairs_in_allans_style():
    from calibrated_assistant.graph_memory import parse_day, split_pair
    assert parse_day("ميزان من 15/12", "2026-12-30") == "2026-12-15"
    assert parse_day("since 2026-11-02", "2026-12-30") == "2026-11-02"
    assert parse_day("بدون تاريخ", "2026-12-30") is None
    assert split_pair("Martin | QANTS") == ("Martin", "QANTS") and split_pair("Martin") is None


def test_chat_commands_need_a_colon_so_normal_questions_stay_chat():
    tb = pytest.importorskip("calibrated_assistant.telegram_bot")
    assert tb.toolkit_kind("شو تغيّر بالسوق اليوم؟") is None
    assert tb.toolkit_kind("شو تغيّر: ميزان من 15/12") == "graph_changes"
    assert tb.toolkit_kind("اربط بين: Martin | QANTS") == "graph_link"
    assert tb.toolkit_kind("خط زمني: Martin") == "graph_timeline"
    assert tb.toolkit_kind("احفظ بذاكرة الربط: Martin من AGIQ") == "graph_save"
    assert tb.toolkit_kind("افحص أرقام التقرير: x") == "numbers"
