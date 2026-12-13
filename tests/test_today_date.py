"""Fix 1 (12 Dec 2026 test): today's date (owner's time zone) is in the system prompt of EVERY model request."""
import json
from datetime import datetime, timezone

import httpx

from calibrated_assistant import clock
from calibrated_assistant.models import OpenAICompatModel


def _model(monkeypatch, seen):
    monkeypatch.setenv("GROQ_API_KEY", "test-key-not-real")

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content":
                              '{"answer": "yes", "confidence": 0.7, "rationale": "r"}'}}]})
    return OpenAICompatModel(transport=httpx.MockTransport(handler), sleep=lambda s: None)


def test_date_line_uses_owner_time_zone():
    late = datetime(2026, 12, 12, 22, 30, tzinfo=timezone.utc)     # 00:30 on 13 Dec in Jerusalem (UTC+2)
    line = clock.date_line(late, "Asia/Jerusalem")
    assert line.startswith(clock.MARKER)
    assert "2026-12-13" in line and "Sunday 13 December 2026" in line and "Asia/Jerusalem" in line
    assert "2026-12-12" in clock.date_line(late, "UTC")


def test_default_zone_is_jerusalem_and_env_override(monkeypatch):
    monkeypatch.delenv("OTHMAN_TZ", raising=False)
    assert clock.zone()[1] == "Asia/Jerusalem"
    monkeypatch.setenv("OTHMAN_TZ", "UTC")
    assert clock.zone()[1] == "UTC"
    monkeypatch.setenv("OTHMAN_TZ", "Not/AZone")
    assert clock.zone()[1] == "UTC"                                  # unknown zone never breaks a request


def test_with_date_is_added_once():
    s = clock.with_date("SYSTEM", datetime(2026, 12, 12, 10, tzinfo=timezone.utc))
    assert s.startswith(clock.MARKER) and s.endswith("SYSTEM")
    assert clock.with_date(s) == s


def test_every_request_kind_carries_today(monkeypatch):
    seen = []
    m = _model(monkeypatch, seen)
    m.now = lambda: datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)
    m.answer("The speed of light is about 299,792 km/s.")                 # judge (calibration)
    m.complete_json("router prompt", "hello")                              # router
    m.converse("chat prompt", [{"role": "user", "content": "شو تاريخ اليوم؟"}])   # chat
    assert len(seen) == 3
    for body in seen:
        sys_msg = body["messages"][0]
        assert sys_msg["role"] == "system"
        assert sys_msg["content"].startswith(clock.MARKER)
        assert "2026-12-12" in sys_msg["content"]


def test_date_is_computed_fresh_per_request(monkeypatch):
    seen = []
    m = _model(monkeypatch, seen)
    days = iter([datetime(2026, 12, 12, 9, tzinfo=timezone.utc), datetime(2026, 12, 14, 9, tzinfo=timezone.utc)])
    m.now = lambda: next(days)
    m.converse("p", [{"role": "user", "content": "a"}])
    m.converse("p", [{"role": "user", "content": "b"}])
    assert "2026-12-12" in seen[0]["messages"][0]["content"]
    assert "2026-12-14" in seen[1]["messages"][0]["content"]
