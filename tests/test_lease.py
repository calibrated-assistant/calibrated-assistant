"""Two hosts (box + PC), one Telegram bot: a leader lease so only one answers, and nothing is answered twice."""
import base64
import json

import httpx

from calibrated_assistant import lease as L
from calibrated_assistant import taskrun, tasks as taskmod
from calibrated_assistant import telegram_bot as tb
from tests.test_telegram import OWNER, FakeApi, make_bot, upd


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def pair(tmp_path, ttl=60):
    store = L.DirLeaseStore(tmp_path / "lease")
    ca, cb = Clock(), Clock()
    return (L.Lease(store, "box", ttl=ttl, clock=ca, owner_id=111), ca,
            L.Lease(store, "pc-bot", ttl=ttl, clock=cb, owner_id=111), cb, store)


def test_only_one_host_leads_and_the_other_stands_by(tmp_path):
    a, ca, b, cb, _ = pair(tmp_path)
    assert a.tick() and a.is_leader()
    assert not b.tick() and not b.is_leader() and b.holder == "box"


def test_standby_takes_over_after_expiry_and_old_leader_cannot_lead_on_stale_time(tmp_path):
    a, ca, b, cb, _ = pair(tmp_path)
    a.tick()
    ca.t = cb.t = 1000 + 61                         # the leader's host froze for a minute
    assert not a.is_leader()                        # its own view expired first (margin)
    assert b.tick() and b.is_leader()
    assert not a.tick() and a.holder == "pc-bot"    # when it wakes it sees it lost


def test_graceful_stop_hands_over_at_once(tmp_path):
    a, ca, b, cb, _ = pair(tmp_path)
    a.tick()
    a.release()
    assert b.tick() and b.is_leader()


def test_offset_travels_with_the_lease_so_the_new_leader_does_not_repeat_answers(tmp_path):
    a, ca, b, cb, _ = pair(tmp_path)
    a.tick()
    a.set_offset(500)
    a.tick()
    ca.t = cb.t = 1100
    b.tick()
    assert b.shared_offset() == 500
    b.set_offset(400)                                # never goes backwards
    assert b.shared_offset() == 500


def test_extra_flags_are_shared(tmp_path):
    a, ca, b, cb, _ = pair(tmp_path)
    a.tick()
    a.set_extra("kb1", 1)
    a.tick()
    b.tick()
    assert b.extra.get("kb1") == 1


def test_on_acquire_reports_the_previous_holder(tmp_path):
    a, ca, b, cb, _ = pair(tmp_path)
    seen = []
    b.on_acquire = seen.append
    a.tick()
    ca.t = cb.t = 1100
    b.tick()
    assert seen == ["box"]


def test_cas_loss_means_follower(tmp_path):
    a, ca, b, cb, store = pair(tmp_path)
    real = store.write
    calls = []

    def racing(data, token):
        if not calls:
            calls.append(1)
            real({"holder": "pc-bot", "epoch": 9, "expires": 9999, "offset": 0}, token)   # someone wins first
        return real(data, token)
    store.write = racing
    assert not a.tick() and not a.is_leader()


# ------------------------------------------------------------ the GitHub store (mocked API)

def fake_github():
    state = {"files": {}, "refs": {"main": "abc"}, "n": 0}

    def handler(req: httpx.Request):
        path = req.url.path
        hdr = {"Date": "Sat, 05 Dec 2026 10:00:00 GMT"}
        if path.endswith("/git/ref/heads/lease"):
            return httpx.Response(200 if "lease" in state["refs"] else 404, json={"object": {"sha": "x"}}, headers=hdr)
        if path.endswith("/git/ref/heads/main"):
            return httpx.Response(200, json={"object": {"sha": "abc"}}, headers=hdr)
        if path.endswith("/git/refs") and req.method == "POST":
            state["refs"]["lease"] = "abc"
            return httpx.Response(201, json={}, headers=hdr)
        if "/contents/" in path:
            if req.method == "GET":
                if "f" not in state["files"]:
                    return httpx.Response(404, json={}, headers=hdr)
                content, sha = state["files"]["f"]
                return httpx.Response(200, json={"content": base64.b64encode(content).decode(), "sha": sha}, headers=hdr)
            body = json.loads(req.content)
            cur = state["files"].get("f")
            if (cur and body.get("sha") != cur[1]) or (not cur and body.get("sha")):
                return httpx.Response(409, json={"message": "conflict"}, headers=hdr)
            state["n"] += 1
            state["files"]["f"] = (base64.b64decode(body["content"]), f"sha{state['n']}")
            return httpx.Response(200, json={"content": {"sha": f"sha{state['n']}"}}, headers=hdr)
        return httpx.Response(500, json={}, headers=hdr)
    return httpx.MockTransport(handler), state


def test_github_store_roundtrip_and_conflict():
    transport, state = fake_github()
    s1 = L.GitHubLeaseStore("o/r", "tok", transport=transport)
    s2 = L.GitHubLeaseStore("o/r", "tok", transport=transport)
    assert s1.read() == (None, None)
    s1.write({"holder": "box"}, None)
    data, sha = s1.read()
    assert data == {"holder": "box"}
    s2.write({"holder": "pc"}, sha)                  # s2 wins
    try:
        s1.write({"holder": "box2"}, sha)
        raise AssertionError("stale sha must lose")
    except L._CasLost:
        pass
    assert "lease" in state["refs"]


def test_lease_over_github_store_picks_one_leader():
    transport, _ = fake_github()
    a = L.Lease(L.GitHubLeaseStore("o/r", "tok", transport=transport), "box", clock=lambda: 1.0e9)
    b = L.Lease(L.GitHubLeaseStore("o/r", "tok", transport=transport), "pc-bot", clock=lambda: 1.0e9)
    assert a.tick() and not b.tick()


# ------------------------------------------------------------ the bot honours the lease

class FakeLease:
    def __init__(self, leader=True, offset=0):
        self.leader, self.offset, self.extra, self.sets = leader, offset, {}, []

    def is_leader(self):
        return self.leader

    def shared_offset(self):
        return self.offset

    def set_offset(self, n):
        self.sets.append(n)

    def set_extra(self, k, v):
        self.extra[k] = v

    def start(self):
        pass

    def stop(self):
        pass


def test_follower_drops_updates_and_leader_skips_ones_the_other_host_handled(tmp_path):
    bot, api, _ = make_bot(tmp_path)
    bot.lease = FakeLease(leader=False)
    bot.handle_update(upd(10, OWNER, "/help"))
    assert api.sent == []                               # standby: stays silent
    bot.lease = FakeLease(leader=True, offset=20)
    bot.handle_update(upd(10, OWNER, "/help"))
    assert api.sent == []                               # the other host already answered update 10
    bot.handle_update(upd(25, OWNER, "/help"))
    assert len(api.sent) == 1


def test_handled_update_publishes_its_offset(tmp_path):
    bot, api, _ = make_bot(tmp_path)
    bot.lease = FakeLease()
    bot._mark_handled({"update_id": 41})
    assert bot.lease.sets[-1] == 42 and bot.offsets.load() == 42


# ------------------------------------------------------------ the task worker only runs on the leader

def test_worker_is_gated_and_adopts_tasks_after_takeover(tmp_path):
    store = taskmod.TaskStore(tmp_path / "tasks.json")
    leader = [False]
    w = taskrun.TaskWorker(store, model=None, library=None, notes=None, sync=None, audit=None,
                           send=lambda *a, **k: None, executor="pc-bot", gate=lambda: leader[0])
    t = store.add("think", "what is calibration")
    assert w.tick() is False                            # standby does not run tasks
    assert store.get(t.id).status == "queued"
    running = store.claim_next("box")                   # the old leader was in the middle of it
    assert running.status == "running"
    leader[0] = True
    assert w.adopt("box") == 1                          # the new leader queues it again
    assert store.get(t.id).status == "queued" and store.get(t.id).executor == "pc-bot"
    w._active = 1
    store.claim_next("pc-bot")
    assert w.adopt("box") == 0                          # never steals a task this host is running right now


def test_ctx_check_raises_lostleader_when_gate_closes(tmp_path):
    store = taskmod.TaskStore(tmp_path / "tasks.json")
    t = store.add("think", "what is calibration")
    ctx = taskrun.Ctx(t, store, gate=lambda: False)
    try:
        ctx.check()
        raise AssertionError("must raise")
    except taskrun.LostLeader:
        pass


def test_run_bot_helpers_build_a_lease_only_with_sync(tmp_path):
    class S:
        device = "pc-bot"
    assert tb.build_lease({}, None, 1) is None
    lease = tb.build_lease({"OTHMAN_SYNC": "dir", "OTHMAN_SYNC_DIR": str(tmp_path)}, S(), 111)
    assert lease is not None and lease.device == "pc-bot"
    assert tb.build_lease({"OTHMAN_SYNC": "dir", "OTHMAN_SYNC_DIR": str(tmp_path), "OTHMAN_LEASE": "0"}, S(), 111) is None


def test_owner_id_can_be_adopted_on_a_second_host(tmp_path):
    o = tb.OwnerStore(tmp_path / "o.json")
    o.adopt_id(111)
    assert o.load()["user_id"] == 111
    assert o.adopt_id(999)["user_id"] == 111            # never replaced


def test_windows_installer_has_no_secrets_and_registers_a_hidden_logon_task():
    from pathlib import Path
    s = (Path(__file__).resolve().parent.parent / "scripts" / "install-othman-bot.ps1").read_text(encoding="utf-8")
    assert "Register-ScheduledTask" in s and "-AtLogOn" in s and "RestartCount" in s and "-DryRun" not in s.split("param(")[0]
    import re
    assert not re.search(r"gsk_[A-Za-z0-9]{10,}|ghp_[A-Za-z0-9]{10,}|\d{8,10}:AA[\w-]{20,}", s)


# ------------------------------------------------------------ the always-on host (Fly) is the preferred leader

def trio(tmp_path):
    store = L.DirLeaseStore(tmp_path / "lease")
    c = Clock()
    box = L.Lease(store, "box", clock=c, owner_id=111)
    fly = L.Lease(store, "fly", clock=c, owner_id=111, prefer=True)
    return box, fly, c, store


def test_preferred_host_takes_the_lease_back_from_a_standby_leader(tmp_path):
    box, fly, c, _ = trio(tmp_path)
    box.tick()
    assert box.is_leader()
    assert not fly.tick() and not fly.is_leader()          # asks, does not steal
    assert box.tick() is False and not box.is_leader()      # the box hands over at its next renewal
    assert fly.tick() and fly.is_leader() and fly.holder == "fly"
    assert not box.tick() and box.holder == "fly"           # now the box is the standby


def test_standby_does_not_grab_a_free_lease_while_the_preferred_host_is_asking(tmp_path):
    box, fly, c, store = trio(tmp_path)
    box.tick()
    fly.tick()                                              # asks
    c.t += 1
    other = L.Lease(store, "pc-bot", clock=c, owner_id=111)
    box.tick()                                              # hands over (expires=0)
    assert not other.tick() and not other.is_leader()
    assert fly.tick()


def test_leader_waits_for_the_answer_in_flight_before_yielding(tmp_path):
    box, fly, c, _ = trio(tmp_path)
    busy = [True]
    box.can_yield = lambda: not busy[0]
    box.tick()
    fly.tick()
    assert box.tick() and box.is_leader()                   # mid-answer: keeps the lease (and the request)
    busy[0] = False
    assert box.tick() is False
    assert fly.tick()


def test_preferred_host_leads_and_standby_waits_when_it_dies_then_returns(tmp_path):
    box, fly, c, _ = trio(tmp_path)
    fly.tick()
    assert fly.is_leader() and not box.tick()
    c.t += 70                                               # fly stops renewing (deploy / crash)
    assert box.tick() and box.is_leader()
    c.t += 5
    fly.tick()
    box.tick()
    assert fly.tick() and fly.is_leader() and not box.is_leader()


def test_a_bystanders_write_does_not_make_the_leader_step_down(tmp_path):
    a, ca, b, cb, store = pair(tmp_path)
    a.tick()
    real = store.write
    hit = []

    def noisy(data, token):
        if not hit:
            hit.append(1)
            cur, tok = store.read()
            real({**cur, "extra": {"x": 1}}, tok)           # someone touched the file between our read and write
        return real(data, token)
    store.write = noisy
    assert a.tick() and a.is_leader()                       # re-read and retried instead of stepping down


def test_prefer_flag_comes_from_the_environment(tmp_path):
    class S:
        device = "fly"
    env = {"OTHMAN_SYNC": "dir", "OTHMAN_SYNC_DIR": str(tmp_path)}
    assert tb.build_lease(env, S(), 1).prefer is False
    assert tb.build_lease({**env, "OTHMAN_LEASE_PREFER": "1"}, S(), 1).prefer is True


def test_bot_is_idle_only_when_no_update_is_being_answered(tmp_path):
    bot, api, _ = make_bot(tmp_path)
    assert bot.idle()
    bot._busy_since = 5.0
    assert not bot.idle()
