"""Shared knowledge store: append-only events, per-record last-writer-wins, tombstones, outbox, GitHub backend."""
import base64
import gzip
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from calibrated_assistant.books import Library
from calibrated_assistant.notes import Notes
from calibrated_assistant.sync import (
    DirBackend, GitHubBackend, SyncError, SyncedStore, build_sync, decode_event, encode_event,
)

FAKE_TOKEN = "ghp_" + "A1b2C3d4E5" * 4   # shape only, not a real token
T0 = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)


class Clock:
    def __init__(self, start=T0):
        self.t = start

    def __call__(self):
        return self.t

    def tick(self, seconds=1):
        self.t += timedelta(seconds=seconds)


def device(tmp_path, name, backend, now=None):
    root = tmp_path / name
    lib, notes = Library(root / "books"), Notes(root / "notes.sqlite3")
    store = SyncedStore(backend, library=lib, notes=notes, state_dir=root / "sync", device=name,
                        now=now or Clock(), min_interval=0)
    return store, lib, notes


def test_dir_backend_is_create_only(tmp_path):
    b = DirBackend(tmp_path / "shared")
    assert b.put_new("events/x.json.gz", b"one") is True
    assert b.put_new("events/x.json.gz", b"two") is False
    assert b.get("events/x.json.gz") == b"one" and b.list() == ["events/x.json.gz"]


def test_two_devices_share_sources_and_facts(tmp_path):
    shared = DirBackend(tmp_path / "shared")
    pc, pc_lib, pc_notes = device(tmp_path, "pc", shared)
    box, box_lib, box_notes = device(tmp_path, "box", shared)
    # taught in Claude on the PC
    meta = pc_lib.add_text("Arboria Gazetteer", "Arboria's capital is Oakhaven, a highland city on the river Lynne. " * 4)
    pc.source_put(meta)
    note = pc_notes.add("علان بيتداول عقود أسبوعية", topic="trading")
    pc.note_put(note)
    # read on Telegram on the box
    assert box.pull(force=True) == 2
    assert [b.title for b in box_lib.list()] == ["Arboria Gazetteer"]
    assert box_lib.search("capital of Arboria")[0].book_id == meta.id
    assert box_notes.get(note.id).fact == "علان بيتداول عقود أسبوعية"
    # the box removes the source, the PC sees it gone
    box_lib.delete(meta.id)
    box.source_del(meta.id)
    pc.pull(force=True)
    assert pc_lib.list() == []
    # nothing applied twice, no event file was ever rewritten
    assert box.pull(force=True) == 0
    assert len(shared.list()) == 3


def test_concurrent_edits_converge_to_the_newest_and_never_clobber(tmp_path):
    shared = DirBackend(tmp_path / "shared")
    ca, cb = Clock(), Clock()
    a, _, a_notes = device(tmp_path, "pc", shared, now=ca)
    b, _, b_notes = device(tmp_path, "box", shared, now=cb)
    n = a_notes.add("version zero")
    a.note_put(n)
    b.pull(force=True)
    # both edit offline; the box edits later
    ca.tick(5)
    a.note_put(a_notes.update(n.id, fact="edited on the PC"))
    cb.tick(9)
    b.note_put(b_notes.update(n.id, fact="edited on Telegram"))
    a.pull(force=True)
    b.pull(force=True)
    assert a_notes.get(n.id).fact == b_notes.get(n.id).fact == "edited on Telegram"
    assert len(shared.list()) == 3                     # both edits are kept in the log


def test_delete_is_a_tombstone_an_older_update_cannot_revive(tmp_path):
    shared = DirBackend(tmp_path / "shared")
    ca, cb = Clock(), Clock()
    a, _, a_notes = device(tmp_path, "pc", shared, now=ca)
    b, _, b_notes = device(tmp_path, "box", shared, now=cb)
    n = a_notes.add("a fact to forget")
    a.note_put(n)
    b.pull(force=True)
    cb.tick(1)
    b.note_put(b_notes.update(n.id, fact="an older edit"))   # t+1
    ca.tick(10)
    a_notes.forget(n.id)
    a.note_del(n.id)                                         # t+10
    b.pull(force=True)
    a.pull(force=True)
    assert a_notes.get(n.id) is None and b_notes.get(n.id) is None


def test_offline_writes_wait_in_the_outbox(tmp_path):
    class Flaky(DirBackend):
        down = True

        def put_new(self, name, data):
            if self.down:
                raise SyncError("network error: ConnectError")
            return super().put_new(name, data)

        def list(self):
            if self.down:
                raise SyncError("network error: ConnectError")
            return super().list()

    shared = Flaky(tmp_path / "shared")
    a, _, a_notes = device(tmp_path, "pc", shared)
    a.note_put(a_notes.add("written while offline"))
    assert a.status()["pending_push"] == 1 and "network" in a.status()["last_error"]
    assert a.pull(force=True) == 0                            # reads keep working locally
    shared.down = False
    a.pull(force=True)
    assert a.status()["pending_push"] == 0 and len(shared.list()) == 1
    b, _, b_notes = device(tmp_path, "box", shared)
    b.pull(force=True)
    assert b_notes.list()[0].fact == "written while offline"


def test_first_run_publishes_what_a_device_already_has(tmp_path):
    shared = DirBackend(tmp_path / "shared")
    root = tmp_path / "pc"
    lib, notes = Library(root / "books"), Notes(root / "notes.sqlite3")
    lib.add_text("Old Book", "Something learned long ago about river Lynne and its bridges. " * 4)
    notes.add("an old fact")
    a = SyncedStore(shared, library=lib, notes=notes, state_dir=root / "sync", device="pc", min_interval=0)
    a.pull(force=True)
    b, b_lib, b_notes = device(tmp_path, "box", shared)
    b.pull(force=True)
    assert [x.title for x in b_lib.list()] == ["Old Book"] and b_notes.list()[0].fact == "an old fact"
    a.pull(force=True)
    assert len(shared.list()) == 2                            # bootstrap runs once


def test_pull_is_throttled(tmp_path):
    shared = DirBackend(tmp_path / "shared")
    t = [0.0]
    a = SyncedStore(shared, library=None, notes=Notes(tmp_path / "n.sqlite3"), state_dir=tmp_path / "s",
                    device="pc", min_interval=15, clock=lambda: t[0])
    calls = []
    orig = shared.list
    shared.list = lambda: calls.append(1) or orig()
    a.pull()
    a.pull()
    t[0] = 20
    a.pull()
    assert len(calls) == 2


def test_bad_event_is_skipped_not_fatal(tmp_path):
    shared = DirBackend(tmp_path / "shared")
    shared.put_new("events/20261204T120000000000Z-evil-0123456789ab.json.gz", gzip.compress(b"not json"))
    shared.put_new("events/20261204T120001000000Z-evil-0123456789ac.json.gz",
                   encode_event({"kind": "note.put", "key": "note:x-1", "t": "20261204T120001000000Z",
                                 "device": "evil", "id": "1", "data": {"fact": "token ghp_" + "Z" * 36}}))
    a, _, notes = device(tmp_path, "pc", shared)
    a.pull(force=True)
    assert notes.count() == 0                                 # secrets are refused even from the log
    with pytest.raises(SyncError):
        decode_event(encode_event({"kind": "drop.tables", "key": "x"}))


# ------------------------------------------------------------------ GitHub backend (mock transport)

class FakeGitHub:
    def __init__(self, *, private=True):
        self.files, self.private, self.requests, self.conflicts = {}, private, [], 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.headers["Authorization"] == f"Bearer {FAKE_TOKEN}"
        path = request.url.path
        if path == "/repos/me/othman-knowledge":
            return httpx.Response(200, json={"private": self.private, "permissions": {"push": True}, "default_branch": "main"})
        if path.endswith("/git/trees/main"):
            if not self.files:
                return httpx.Response(409, json={"message": "Git Repository is empty."})
            return httpx.Response(200, json={"truncated": False, "tree": [{"path": p, "type": "blob"} for p in self.files]
                                             + [{"path": "events", "type": "tree"}]})
        if "/contents/" in path:
            name = path.split("/contents/", 1)[1]
            if request.method == "GET":
                return httpx.Response(200, content=self.files[name]) if name in self.files else httpx.Response(404)
            if request.method == "PUT":
                if self.conflicts:
                    self.conflicts -= 1
                    return httpx.Response(409, json={"message": "is at x but expected y"})
                if name in self.files:
                    return httpx.Response(422, json={"message": "sha wasn't supplied"})
                self.files[name] = base64.b64decode(json.loads(request.content)["content"])
                return httpx.Response(201, json={})
        return httpx.Response(404)


def gh(fake, **kw):
    return GitHubBackend("me/othman-knowledge", FAKE_TOKEN, transport=httpx.MockTransport(fake), sleep=lambda s: None, **kw)


def test_github_backend_append_only_roundtrip(tmp_path):
    fake = FakeGitHub()
    backend = gh(fake)
    assert backend.check()["private"] is True
    assert backend.list() == []                                # empty repo
    a, _, a_notes = device(tmp_path, "pc", backend)
    a.note_put(a_notes.add("shared through a private repo"))
    fake.conflicts = 2                                         # another writer moved the branch twice
    a.note_put(a_notes.add("second fact"))
    assert len(fake.files) == 2 and all(n.startswith("events/") for n in fake.files)
    assert backend.put_new(next(iter(fake.files)), b"overwrite?") is False   # never overwrites
    assert not any(r.method == "DELETE" for r in fake.requests)
    b, _, b_notes = device(tmp_path, "box", gh(fake))
    b.pull(force=True)
    assert sorted(n.fact for n in b_notes.list()) == ["second fact", "shared through a private repo"]


def test_github_backend_refuses_public_repo_and_never_leaks_the_token(tmp_path, caplog):
    with pytest.raises(SyncError, match="private"):
        gh(FakeGitHub(private=False)).check()

    def down(request):
        raise httpx.ConnectError(f"failed for {FAKE_TOKEN}")
    with pytest.raises(SyncError) as e:
        gh(down).list()
    assert FAKE_TOKEN not in str(e.value)
    with pytest.raises(SyncError):
        GitHubBackend("not a repo", FAKE_TOKEN)


# ------------------------------------------------------------------ configuration

def test_build_sync_is_off_by_default_and_falls_back_to_local(tmp_path, caplog):
    lib, notes = Library(tmp_path / "b"), Notes(tmp_path / "n.sqlite3")
    env = {"OTHMAN_DATA_DIR": str(tmp_path / "data")}
    assert build_sync(env, library=lib, notes=notes) is None
    assert build_sync(dict(env, OTHMAN_SYNC="off"), library=lib, notes=notes) is None
    # github without a token: warning, local only
    assert build_sync(dict(env, OTHMAN_SYNC="github", OTHMAN_SYNC_REPO="me/x"), library=lib, notes=notes) is None
    assert build_sync(dict(env, OTHMAN_SYNC="nonsense"), library=lib, notes=notes) is None
    store = build_sync(dict(env, OTHMAN_SYNC="dir", OTHMAN_SYNC_DIR=str(tmp_path / "shared"), OTHMAN_SYNC_DEVICE="My PC"),
                       library=lib, notes=notes)
    assert store is not None and store.device == "my-pc"
    assert (tmp_path / "data" / "sync" / "state.json").exists()


# ------------------------------------------------------------------ wiring: Claude (MCP) writes, Telegram reads

def test_claude_writes_reach_the_telegram_bot(tmp_path):
    from tests.test_mcp_server import call, make
    from tests.test_telegram import make_bot

    shared = DirBackend(tmp_path / "shared")
    pc, pc_lib, pc_notes = device(tmp_path, "pc", shared)
    d, svc = make(library=pc_lib, notes=pc_notes)
    svc.sync = pc
    err, out, _ = call(d, "othman_remember", {"fact": "Allan trades weekly SPY options", "topic": "trading"})
    assert not err
    err, src, _ = call(d, "othman_add_source", {"title": "Lynne Notes", "text": "The river Lynne floods every spring. " * 6})
    assert not err
    assert call(d, "othman_about")[1]["sync"]["enabled"] is True

    box, box_lib, box_notes = device(tmp_path, "box", shared)
    bot, api, _ = make_bot(tmp_path / "tg")
    bot.library, bot.notes, bot.sync = box_lib, box_notes, box
    text = bot._format_books("en")
    assert "Lynne Notes" in text and "Remembered facts from Claude: 1" in text
    facts = bot._note_hits("Which options does Allan trade weekly?", min_overlap=2)
    assert facts and facts[0].text == "Allan trades weekly SPY options"
    assert bot._note_hits("hello there", min_overlap=2) == []  # ordinary chat is not hijacked
    # deleting on Telegram removes it for Claude too
    bot._delete_book(src["id"], "en")
    call(d, "othman_forget", {"id": out["id"]})
    pc.pull(force=True)
    box.pull(force=True)
    assert pc_lib.list() == [] and box_notes.count() == 0


def test_an_edit_after_seeing_a_newer_version_wins_even_with_a_slow_clock(tmp_path):
    shared = DirBackend(tmp_path / "shared")
    slow, fast = Clock(T0), Clock(T0 + timedelta(hours=1))   # the PC clock is an hour behind
    a, _, a_notes = device(tmp_path, "pc", shared, now=slow)
    b, _, b_notes = device(tmp_path, "box", shared, now=fast)
    n = b_notes.add("from the box")
    b.note_put(n)
    a.pull(force=True)
    a.note_put(a_notes.update(n.id, fact="corrected on the PC afterwards"))
    b.pull(force=True)
    assert b_notes.get(n.id).fact == "corrected on the PC afterwards"
