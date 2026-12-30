"""Strict structured outputs (Groq json_schema, strict=true) for every calibrated verdict, with a json_object fallback."""
import json

import pytest

from calibrated_assistant import models
from calibrated_assistant.models import ANSWER_SCHEMA, OpenAICompatModel, response_format


class Resp:
    def __init__(self, status, payload):
        self.status_code, self._p, self.headers = status, payload, {}
        self.content = json.dumps(payload).encode()

    def json(self):
        return self._p

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def ok(text):
    return Resp(200, {"choices": [{"message": {"content": text}}]})


class FakeHTTP:
    def __init__(self, *replies):
        self.replies, self.bodies = list(replies), []

    def post(self, url, json=None, headers=None):
        self.bodies.append(json)
        return self.replies.pop(0)


def make(monkeypatch, *replies, model="openai/gpt-oss-120b", base="https://api.groq.com/openai/v1"):
    monkeypatch.setenv("GROQ_API_KEY", "test-key-not-real")
    m = OpenAICompatModel(model, base_url=base, fallbacks=(), sleep=lambda s: None)
    m._http = FakeHTTP(*replies)
    m.error_retry_waits = ()
    return m


VERDICT = '{"answer": "yes", "confidence": 0.8, "rationale": "known fact"}'


def test_schema_is_strict_ready():
    assert ANSWER_SCHEMA["additionalProperties"] is False
    assert set(ANSWER_SCHEMA["required"]) == set(ANSWER_SCHEMA["properties"])


def test_answer_uses_strict_json_schema_on_gpt_oss(monkeypatch):
    m = make(monkeypatch, ok(VERDICT))
    a = m.answer("Water boils at 100 C at sea level.")
    assert a.answer == "yes" and a.status == "answered"
    rf = m._http.bodies[0]["response_format"]
    assert rf["type"] == "json_schema" and rf["json_schema"]["strict"] is True
    assert rf["json_schema"]["schema"] == ANSWER_SCHEMA


def test_strict_refusal_falls_back_to_json_object_once(monkeypatch):
    bad = Resp(400, {"error": {"code": "json_validate_failed", "message": "x"}})
    m = make(monkeypatch, bad, ok(VERDICT))
    a = m.answer("Water boils at 100 C at sea level.")
    assert a.answer == "yes" and m.strict_failures == 1
    assert [b["response_format"]["type"] for b in m._http.bodies] == ["json_schema", "json_object"]


def test_switch_off_and_unsupported_models_keep_json_object(monkeypatch):
    monkeypatch.setenv("OTHMAN_STRICT_JSON", "0")
    assert response_format("openai/gpt-oss-120b", ANSWER_SCHEMA) == {"type": "json_object"}
    monkeypatch.delenv("OTHMAN_STRICT_JSON")
    assert response_format("allam-2-7b", ANSWER_SCHEMA) == {"type": "json_object"}
    assert response_format("openai/gpt-oss-120b", None) == {"type": "json_object"}
    m = make(monkeypatch, ok(VERDICT), model="gemini-2.5-flash",
             base="https://generativelanguage.googleapis.com/v1beta/openai")
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    m.answer("x")
    assert m._http.bodies[0]["response_format"] == {"type": "json_object"}


def test_complete_json_passes_a_caller_schema(monkeypatch):
    schema = {"type": "object", "properties": {"facts": {"type": "array", "items": {"type": "string"}}},
              "required": ["facts"], "additionalProperties": False}
    m = make(monkeypatch, ok('{"facts": ["a"]}'))
    assert json.loads(m.complete_json("s", "u", schema=schema, schema_name="facts")) == {"facts": ["a"]}
    rf = m._http.bodies[0]["response_format"]
    assert rf["json_schema"]["name"] == "facts" and rf["json_schema"]["schema"] == schema


def test_free_text_chat_has_no_response_format(monkeypatch):
    m = make(monkeypatch, ok("hello"))
    assert m.converse("s", [{"role": "user", "content": "hi"}]) == "hello"
    assert "response_format" not in m._http.bodies[0]
