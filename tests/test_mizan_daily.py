"""scripts/mizan_daily.py: send-time rule, idempotency, logging and alerts. No network: httpx.MockTransport."""
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

spec = importlib.util.spec_from_file_location("mizan_daily", Path(__file__).resolve().parents[1] / "scripts" / "mizan_daily.py")
md = importlib.util.module_from_spec(spec)
spec.loader.exec_module(md)
TZ = md.jerusalem()
KEY = "mzk_" + "A" * 40


def jt(h, m=0, day=15):
    return datetime(2026, 12, day, h, m, tzinfo=TZ)


def q(i, closes, status="open", opens=None):
    return {"question_id": f"mzpool-2026-12-15-0{i}", "question": f"q{i}?", "status": status,
            "closes_at": closes.isoformat(), "opens_at": (opens or jt(0)).isoformat()}


def args(tmp, **kw):
    base = dict(state_dir=str(tmp), base_url="https://mizan.test", min_lead=10, dry_run=False, think=False,
                execute=True, approval_ref="owner approval test")
    base.update(kw)
    return SimpleNamespace(**base)


class Server:
    def __init__(self, questions, check_status=200):
        self.questions, self.check_status, self.checks = questions, check_status, []

    def handler(self, req: httpx.Request):
        if req.url.path == "/v1/pool":
            return httpx.Response(200, json={"day": "2026-12-15", "questions": self.questions})
        if req.url.path == "/v1/check":
            body = json.loads(req.content)
            assert req.headers["X-API-Key"] == KEY
            self.checks.append(body)
            if self.check_status == 200:
                cj = json.dumps({"agent_id": body["agent_id"], "pool_id": body["question_id"]})
                return httpx.Response(200, json={"prediction_id": "mzp_1", "canonical_json": cj, "echo": KEY})
            return httpx.Response(self.check_status, json={"error": "nope", "api_key": KEY})
        return httpx.Response(404)

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self.handler))


def env():
    return {md.GUARD_ENV: md.GUARD_VALUE}


def think(_q):
    return {"answer": "yes", "confidence": 0.6, "p_yes": 0.6, "first_source": "test", "fetch_log": []}


@pytest.fixture
def keyfile(tmp_path):
    p = tmp_path / "mizan_key"
    p.write_text(KEY)
    return p


def test_send_at_is_ten_jerusalem_when_nothing_closes_early():
    assert md.send_at_for(jt(0).date(), [q(1, jt(21)), q(2, jt(18))], TZ) == jt(10)


def test_send_at_moves_two_hours_before_an_early_close():
    assert md.send_at_for(jt(0).date(), [q(1, jt(21)), q(2, jt(11, 30))], TZ) == jt(9, 30)


def test_send_at_uses_jerusalem_not_the_pc_zone():
    utc_close = datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)   # 11:00 Jerusalem (UTC+2 in December)
    assert md.send_at_for(jt(0).date(), [q(1, utc_close)], TZ) == jt(9)


def test_closed_or_closing_questions_are_never_sendable():
    now = jt(10).astimezone(timezone.utc)
    qs = [q(1, jt(21)), q(2, jt(10, 5)), q(3, jt(9)), q(4, jt(21), status="closed"), q(5, jt(21), opens=jt(11))]
    assert [x["question_id"][-1] for x in md.sendable(qs, now, timedelta(minutes=10))] == ["1"]


def test_waits_before_send_at(tmp_path, keyfile):
    s = Server([q(1, jt(21))])
    rc = md.run(args(tmp_path), now=jt(9, 0), http=s.client(), think=think, env=env(), key_file=keyfile, notify=lambda t: (True, "x"))
    assert rc == 0 and s.checks == []
    assert "WAIT until 2026-12-15T10:00" in (tmp_path / "mizan-daily.log").read_text()


def test_sends_once_logs_full_response_without_the_key(tmp_path, keyfile):
    s = Server([q(1, jt(21)), q(2, jt(22))])
    alerts = []
    rc = md.run(args(tmp_path), now=jt(10, 1), http=s.client(), think=think, env=env(), key_file=keyfile,
                notify=lambda t: (alerts.append(t) or True, "x"))
    assert rc == 0 and len(s.checks) == 2 and alerts == []
    log = (tmp_path / "mizan-daily.log").read_text()
    sends = [ln for ln in log.splitlines() if " SEND " in ln]
    assert len(sends) == 2 and all("status=200 agent_id=calibrated-assistant question_id=" in ln for ln in sends)
    assert KEY not in log and "mzk_" not in log
    run_json = next((tmp_path / "runs").glob("*/run.json")).read_text()
    assert KEY not in run_json and '"http_status": 200' in run_json
    assert (tmp_path / "sent-2026-12-15.json").exists()
    # the next hourly run sends nothing
    rc = md.run(args(tmp_path), now=jt(11, 0), http=s.client(), think=think, env=env(), key_file=keyfile, notify=lambda t: (True, "x"))
    assert rc == 0 and len(s.checks) == 2


def test_rejection_alerts_once_and_does_not_mark_the_day(tmp_path, keyfile):
    s = Server([q(1, jt(21))], check_status=422)
    alerts = []
    note = lambda t: (alerts.append(t) or True, "x")
    md.run(args(tmp_path), now=jt(10, 1), http=s.client(), think=think, env=env(), key_file=keyfile, notify=note)
    md.run(args(tmp_path), now=jt(11, 1), http=s.client(), think=think, env=env(), key_file=keyfile, notify=note)
    assert len(alerts) == 1 and "rejected" in alerts[0]
    assert not (tmp_path / "sent-2026-12-15.json").exists()
    assert "status=422" in (tmp_path / "mizan-daily.log").read_text()
    assert KEY not in (tmp_path / "mizan-daily.log").read_text()


def test_already_on_file_409_counts_as_done(tmp_path, keyfile):
    s = Server([q(1, jt(21))], check_status=409)
    alerts = []
    md.run(args(tmp_path), now=jt(10, 1), http=s.client(), think=think, env=env(), key_file=keyfile, notify=lambda t: (alerts.append(t) or True, "x"))
    assert alerts == [] and (tmp_path / "sent-2026-12-15.json").exists()


def test_nothing_sent_by_13_alerts(tmp_path, keyfile):
    s = Server([q(1, jt(12, 5))])          # closes 12:05, so at 13:00 nothing is sendable
    alerts = []
    md.run(args(tmp_path), now=jt(13, 0), http=s.client(), think=think, env=env(), key_file=keyfile, notify=lambda t: (alerts.append(t) or True, "x"))
    assert len(alerts) == 1 and "nothing sent by 13:00" in alerts[0] and s.checks == []


def test_dry_run_and_missing_guard_never_send(tmp_path, keyfile):
    s = Server([q(1, jt(21))])
    md.run(args(tmp_path, dry_run=True), now=jt(10, 1), http=s.client(), think=think, env=env(), key_file=keyfile, notify=lambda t: (True, "x"))
    md.run(args(tmp_path), now=jt(10, 1), http=s.client(), think=think, env={}, key_file=keyfile, notify=lambda t: (True, "x"))
    assert s.checks == [] and not (tmp_path / "sent-2026-12-15.json").exists()


def test_stop_file_and_lock(tmp_path, keyfile):
    s = Server([q(1, jt(21))])
    (tmp_path / "STOP").write_text("")
    md.run(args(tmp_path), now=jt(10, 1), http=s.client(), think=think, env=env(), key_file=keyfile, notify=lambda t: (True, "x"))
    (tmp_path / "STOP").unlink()
    (tmp_path / "daily.lock").write_text("123")
    md.run(args(tmp_path), now=jt(10, 1), http=s.client(), think=think, env=env(), key_file=keyfile, notify=lambda t: (True, "x"))
    assert s.checks == []


def test_telegram_errors_never_show_the_token(tmp_path):
    owner = tmp_path / "o.json"
    owner.write_text(json.dumps({"user_id": 42}))
    tok = "123456789:" + "B" * 35
    seen = []

    def h(req):
        seen.append(str(req.url))
        return httpx.Response(401, json={"ok": False})
    ok, why = md.telegram("hi", env={"OTHMAN_TELEGRAM_BOT_TOKEN": tok}, owner_file=owner, http=httpx.Client(transport=httpx.MockTransport(h)))
    assert not ok and tok not in why and seen and md.redact(f"x {tok} y") == "x [redacted] y"
