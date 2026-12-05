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
    """A tiny GitHub: git refs/trees/blobs/commits, plus the repo metadata and contents fallback."""

    def __init__(self, *, private=True):
        self.private, self.requests, self.conflicts = private, [], 0
        self.files: dict[str, bytes] = {}          # path -> content (the tip)
        self.blobs: dict[str, bytes] = {}          # sha -> content
        self.trees: dict[str, list] = {}           # sha -> tree entries
        self.commits: dict[str, dict] = {}         # sha -> {tree, parents}
        self.head: str | None = None               # tip commit sha
        self._n = 0

    def _sha(self, blob: bytes | str) -> str:
        self._n += 1
        import hashlib
        return hashlib.sha1(f"{self._n}:".encode() + (blob if isinstance(blob, bytes) else blob.encode())).hexdigest()

    def _tree_sha(self) -> str | None:
        if self.head:
            return self.commits[self.head]["tree"]
        return None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.headers["Authorization"] == f"Bearer {FAKE_TOKEN}"
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else {}
        if path == "/repos/me/othman-knowledge":
            return httpx.Response(200, json={"private": self.private, "permissions": {"push": True}, "default_branch": "main"})
        # ---- Git Data API
        if path.endswith("/git/ref/heads/main") and method == "GET":
            if not self.head:
                return httpx.Response(404, json={"message": "Not Found"})
            return httpx.Response(200, json={"object": {"sha": self.head, "type": "commit"}})
        if "/git/commits/" in path and method == "GET":
            sha = path.rsplit("/", 1)[-1]
            c = self.commits.get(sha)
            return httpx.Response(200, json=c) if c else httpx.Response(404)
        if path.endswith("/git/blobs") and method == "POST":
            content = base64.b64decode(body["content"]) if body.get("encoding") == "base64" else body.get("content", "").encode()
            sha = self._sha(content)
            self.blobs[sha] = content
            return httpx.Response(201, json={"sha": sha})
        if "/git/blobs/" in path and method == "GET":
            sha = path.rsplit("/", 1)[-1]
            if sha not in self.blobs:
                return httpx.Response(404)
            return httpx.Response(200, content=self.blobs[sha])
        if path.endswith("/git/trees") and method == "POST":
            entries = list(body.get("tree") or [])
            if body.get("base_tree") and body["base_tree"] in self.trees:
                by = {e["path"]: e for e in self.trees[body["base_tree"]]}
                for e in entries:
                    by[e["path"]] = e
                entries = list(by.values())
            sha = self._sha(json.dumps(entries, sort_keys=True))
            self.trees[sha] = entries
            return httpx.Response(201, json={"sha": sha})
        if path.endswith("/git/trees/main") and method == "GET":
            if not self.head:
                return httpx.Response(409, json={"message": "Git Repository is empty."})
            tree = self.trees[self.commits[self.head]["tree"]]
            return httpx.Response(200, json={"truncated": False, "tree": tree + [{"path": "events", "type": "tree"}]})
        if path.endswith("/git/commits") and method == "POST":
            sha = self._sha(body["message"] + body["tree"])
            self.commits[sha] = {"sha": sha, "tree": body["tree"], "parents": body.get("parents") or [],
                                  "message": body["message"]}
            return httpx.Response(201, json={"sha": sha})
        if path.endswith("/git/refs/heads/main") and method == "PATCH":
            if self.conflicts:
                self.conflicts -= 1
                return httpx.Response(409, json={"message": "Update is not a fast forward"})
            wanted, current = body.get("sha"), self.head
            if current and body.get("force") is False and current not in (self.commits.get(wanted) or {}).get("parents", []):
                return httpx.Response(409, json={"message": "Update is not a fast forward"})
            self.head = wanted
            self._rebuild_files()
            return httpx.Response(200, json={"object": {"sha": wanted}})
        if path.endswith("/git/refs") and method == "POST":
            if self.head:
                return httpx.Response(422, json={"message": "Reference already exists"})
            self.head = body["sha"]
            self._rebuild_files()
            return httpx.Response(201, json={"object": {"sha": self.head}})
        # contents API fallback (raw GET)
        if "/contents/" in path and method == "GET":
            name = path.split("/contents/", 1)[1]
            return httpx.Response(200, content=self.files[name]) if name in self.files else httpx.Response(404)
        return httpx.Response(404)

    def _rebuild_files(self):
        self.files = {}
        if not self.head:
            return
        for e in self.trees[self.commits[self.head]["tree"]]:
            if e.get("type") == "blob":
                self.files[e["path"]] = self.blobs[e["sha"]]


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
    commits = [r for r in fake.requests if r.url.path.endswith("/git/commits") and r.method == "POST"]
    assert len(commits) >= 1
    assert backend.put_new(next(iter(fake.files)), b"overwrite?") is False   # never overwrites
    assert not any(r.method == "DELETE" for r in fake.requests)
    # a second start with the same outbox does not add a third file
    n_before = len(fake.files)
    a.flush()
    assert len(fake.files) == n_before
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


def test_many_events_go_in_one_commit_and_a_restart_does_not_duplicate(tmp_path):
    fake = FakeGitHub()
    backend = gh(fake)
    a, _, a_notes = device(tmp_path, "pc", backend)
    for i in range(8):
        a._publish("note.put", f"note:n-{i}", a_notes.add(f"fact number {i} about agents").to_dict(), flush=False)
    n_commits = lambda: sum(1 for r in fake.requests if r.url.path.endswith("/git/commits") and r.method == "POST")
    assert a.status()["pending_push"] == 8
    assert a.flush() == 8 and n_commits() == 1 and len(fake.files) == 8
    # outbox already empty: a second flush is a no-op
    assert a.flush() == 0 and n_commits() == 1
    # simulate a crash that left the files in the outbox *and* already on the remote
    # (copy the event bytes back into the outbox under the same names)
    for name, data in list(fake.files.items()):
        (a.outbox / name.rsplit("/", 1)[-1]).write_bytes(data)
    assert a.flush() == 8 and n_commits() == 1 and len(fake.files) == 8   # no new commit, no new files
    b, _, b_notes = device(tmp_path, "box", gh(fake))
    b.pull(force=True)
    assert b_notes.count() == 8


def test_batch_push_retries_on_non_fast_forward(tmp_path):
    fake = FakeGitHub()
    backend = gh(fake)
    a, _, a_notes = device(tmp_path, "pc", backend)
    fake.conflicts = 2
    a.note_put(a_notes.add("one"))
    a.note_put(a_notes.add("two"))
    # both facts made it, even though the first batch (or two) was told the tip had moved
    assert sorted(n.fact for n in a_notes.list()) == ["one", "two"]
    assert len(fake.files) == 2
    patches = [r for r in fake.requests if r.method == "PATCH" and r.url.path.endswith("/git/refs/heads/main")]
    # at least one 409 was retried (conflicts were consumed)
    assert fake.conflicts == 0 and patches


def test_build_sync_does_not_block_on_the_first_pull(tmp_path):
    """MCP initialize has ~10s. The first pull must not run on the calling thread."""
    import threading, time
    released = threading.Event()

    class Slow(DirBackend):
        def list(self):
            released.wait(timeout=5)
            return super().list()

        def put_many(self, items):
            released.wait(timeout=5)
            return super().put_many(items)

    shared = Slow(tmp_path / "shared")
    lib, notes = Library(tmp_path / "b"), Notes(tmp_path / "n.sqlite3")
    notes.add("already here")
    t0 = time.monotonic()
    store = SyncedStore(shared, library=lib, notes=notes, state_dir=tmp_path / "s", device="pc", min_interval=0)
    store.start()
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0 and store.status()["starting"] is True and store.status()["pending_push"] in (0, 1)
    # initialize / tools/list must not wait
    assert store.pull() == 0
    released.set()
    store._join_start(3)
    store.pull(force=True)
    assert store.status()["starting"] is False
    # the local fact was published once the background pull ran
    assert any(shared.list())



def test_mcp_initialize_does_not_wait_for_sync(tmp_path, monkeypatch):
    import os, threading, time
    from tests.test_mcp_server import make, rpc
    from calibrated_assistant.books import Library
    from calibrated_assistant.notes import Notes
    from calibrated_assistant.sync import DirBackend, SyncedStore

    released = threading.Event()

    class Slow(DirBackend):
        def list(self):
            released.wait(timeout=5)
            return super().list()

        def put_many(self, items):
            released.wait(timeout=5)
            return super().put_many(items)

    env = {"OTHMAN_SYNC": "dir", "OTHMAN_SYNC_DIR": str(tmp_path / "shared"),
           "OTHMAN_SYNC_DEVICE": "pc", "OTHMAN_DATA_DIR": str(tmp_path / "data")}
    # build_sync will construct a real DirBackend; wrap start so the first pull is slow
    import calibrated_assistant.sync as syn
    real_start = syn.SyncedStore.start
    def start(self, *a, **k):
        self.backend = Slow(tmp_path / "shared")
        return real_start(self, *a, **k)
    monkeypatch.setattr(syn.SyncedStore, "start", start)
    monkeypatch.setenv("OTHMAN_SYNC", "dir")
    monkeypatch.setenv("OTHMAN_SYNC_DIR", str(tmp_path / "shared"))
    monkeypatch.setenv("OTHMAN_SYNC_DEVICE", "pc")
    monkeypatch.setenv("OTHMAN_DATA_DIR", str(tmp_path / "data"))
    lib, notes = Library(tmp_path / "b"), Notes(tmp_path / "n.sqlite3")
    store = syn.build_sync(env, library=lib, notes=notes, state_dir=tmp_path / "s")
    from tests.test_mcp_server import make
    d, svc = make(library=lib, notes=notes)
    svc.sync = store
    t0 = time.monotonic()
    r = rpc(d, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "claude"}})
    elapsed = time.monotonic() - t0
    assert "result" in r and elapsed < 1.0
    listed = rpc(d, "tools/list")
    assert "result" in listed and elapsed < 1.0
    released.set()
