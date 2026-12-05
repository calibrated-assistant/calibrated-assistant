"""Background tasks: persistent queue, restart-resume, schedules, worker, sync, Telegram and MCP surfaces."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from calibrated_assistant import tasks as tm
from calibrated_assistant.books import Library
from calibrated_assistant.notes import AuditLog, Notes
from calibrated_assistant.retry import RetryableError
from calibrated_assistant.sync import DirBackend, SyncedStore
from calibrated_assistant.taskrun import Ctx, TaskWorker, find_source
from tests.test_telegram import OWNER, FakeLlm, make_bot, upd

NOW = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)   # 12:00 in Jerusalem


class TaskLlm:
    """Answers each task prompt with a canned JSON; records the prompts."""
    is_stub = False
    name = "task-llm"

    def __init__(self, conf=0.9, enough=True, fail=False):
        self.conf, self.enough, self.fail, self.calls = conf, enough, fail, []

    def complete_json(self, system, user, **kw):
        self.calls.append(system[:40])
        if self.fail:
            raise RetryableError("HTTP 429")
        if "turn the owner's task request" in system.lower():
            return json.dumps({"kind": "research", "topic": user.split("Request:")[-1].strip(), "schedule": None})
        if "sub-questions" in system:
            return json.dumps({"sub_questions": [{"q": "What is ReAct?", "keywords": "ReAct reasoning acting"},
                                                 {"q": "What is Toolformer?", "keywords": "Toolformer tools API"}]})
        if "Answer the user's question using ONLY those excerpts" in system or "excerpts from books" in system:
            return json.dumps({"answer": "From the excerpts.", "confidence": 0.9, "enough": True, "citations": []})
        if "Answer the owner's question using ONLY the sub-answers" in system:
            return json.dumps({"answer": "ReAct interleaves reasoning and acting; Toolformer learns API calls.",
                               "points": [{"text": "ReAct mixes thoughts and actions", "citations": []}],
                               "confidence": self.conf, "enough": self.enough, "open_question": ""})
        if "Summarize this source" in system:
            return json.dumps({"summary": "A paper about tools.", "key_points": ["one", "two"], "coverage": 0.99})
        if "Extract short" in system:
            return json.dumps({"facts": ["ReAct (2210.03629) interleaves reasoning traces and actions.",
                                         "ReAct reduces hallucination on HotpotQA compared with chain-of-thought."]})
        return json.dumps({})


def lib_with_papers(root: Path) -> Library:
    L = Library(root / "books")
    L.add_text("ReAct (2210.03629)", "ReAct interleaves reasoning traces and task-specific actions in language models. " * 30,
               source_kind="file", filename="react.md")
    L.add_text("Toolformer (2302.04761)", "Toolformer teaches a language model to call external tools through APIs. " * 30,
               source_kind="file", filename="toolformer.md")
    return L


def worker_for(root, model=None, **kw):
    store = tm.TaskStore(root / "tasks.sqlite3")
    lib = kw.pop("library", None) or lib_with_papers(root)
    notes = kw.pop("notes", None) or Notes(root / "notes.sqlite3")
    sent = []
    w = TaskWorker(store, model=model or TaskLlm(), library=lib, notes=notes, audit=AuditLog(root / "audit.jsonl"),
                   send=lambda t, text, voice: sent.append((t.id, text, voice)), executor="box", **kw)
    return w, store, sent


# ------------------------------------------------------------------ schedules

def test_schedules_use_jerusalem_time():
    s = tm.parse_schedule("كل يوم الساعة 9 لخّصلي آخر المعلومات", now=NOW)
    assert s == {"type": "daily", "time": "09:00"}
    nxt = tm.next_run(s, NOW)          # 12:00 Jerusalem now -> tomorrow 09:00 Jerusalem = 07:00 UTC
    assert nxt == datetime(2026, 12, 6, 7, 0, tzinfo=timezone.utc)
    once = tm.parse_schedule("ذكرني بعد 10 دقايق أشرب مي", now=NOW)
    assert once["type"] == "once" and tm.parse_iso(once["at"]) == NOW + timedelta(minutes=10)
    assert tm.parse_schedule("every day at 9pm", now=NOW) == {"type": "daily", "time": "21:00"}
    wk = tm.parse_schedule("كل الجمعة الساعة 8", now=NOW)
    assert wk == {"type": "weekly", "weekday": 4, "time": "08:00"}
    assert tm.parse_schedule("شو هو MemGPT؟", now=NOW) is None
    assert tm.normalize_schedule({"type": "interval", "every_minutes": 1}) == {"type": "interval", "every_minutes": 15}
    assert "بتوقيت القدس" in tm.describe_schedule(s, "ar")


# ------------------------------------------------------------------ store, restart, worker

def test_task_runs_in_background_and_pushes_a_cited_calibrated_result(tmp_path):
    w, store, sent = worker_for(tmp_path)
    t = store.add("research", "قارن بين ReAct و Toolformer", lang="ar", params={"topic": "قارن بين ReAct و Toolformer"})
    assert t.status == "queued" and t.steps[0]["msg"].startswith("created")
    assert w.tick() is True
    done = store.get(t.id)
    assert done.status == "done" and done.runs == 1
    assert done.confidence is not None and done.confidence <= 0.95
    assert any("sub-question" in s["msg"] for s in done.steps)
    assert sent and sent[-1][0] == t.id and "ReAct" in sent[-1][1]
    log = (tmp_path / "audit.jsonl").read_text()
    assert "task_start" in log and "task_done" in log


def test_uncited_synthesis_is_capped_like_inference(tmp_path):
    w, store, _ = worker_for(tmp_path, model=TaskLlm(conf=0.99))
    t = store.add("research", "ReAct vs Toolformer", lang="en")
    w.tick()
    assert store.get(t.id).confidence <= 0.70     # no valid citation -> reasoning cap


def test_restart_resumes_a_running_task_then_gives_up_after_max_attempts(tmp_path):
    w, store, sent = worker_for(tmp_path)
    t = store.add("research", "ReAct vs Toolformer", lang="en")
    claimed = store.claim_next("box")
    assert claimed.status == "running"
    # the process dies here; a new process starts
    w2, store2, sent2 = worker_for(tmp_path, library=w.library, notes=w.notes)
    recovered = store2.recover("box")
    assert recovered and store2.get(t.id).status == "queued"
    assert any("resumed" in s["msg"] for s in store2.get(t.id).steps)
    assert w2.tick() is True and store2.get(t.id).status == "done"
    # a task that keeps crashing stops after MAX_ATTEMPTS
    t2 = store2.add("research", "again", lang="en")
    for _ in range(tm.MAX_ATTEMPTS):
        store2.claim_next("box")
        store2.recover("box")
    assert store2.get(t2.id).status == "failed"


def test_groq_rate_limit_backs_off_and_retries_then_fails(tmp_path):
    w, store, sent = worker_for(tmp_path, model=TaskLlm(fail=True))
    t = store.add("summarize", "لخّص ReAct", lang="ar", params={"source": "ReAct"})
    w.tick()
    cur = store.get(t.id)
    assert cur.status == "queued" and tm.parse_iso(cur.next_run_at) > tm.utc_now()
    assert "retry" in cur.steps[-1]["msg"]


def test_cancel_queued_and_running_and_max_runtime(tmp_path):
    w, store, sent = worker_for(tmp_path)
    t = store.add("research", "x y z", lang="ar")
    store.request_cancel(t.id)
    w.tick()
    assert store.get(t.id).status == "canceled" and "لغيت" in sent[-1][1]
    # running: the next step sees the cancel
    t2 = store.add("research", "ReAct", lang="en")
    running = store.claim_next("box")
    store.request_cancel(t2.id)
    ctx = Ctx(running, store)
    with pytest.raises(tm.TaskCanceled):
        ctx.step("next")
    # max runtime
    t3 = store.add("research", "ReAct", lang="en", max_runtime=30)
    r3 = store.claim_next("box")
    clock = [0.0]
    ctx = Ctx(r3, store, clock=lambda: clock[0])
    clock[0] = 31
    with pytest.raises(tm.TaskTimeout):
        ctx.step("slow")


def test_recurring_task_reschedules_and_daily_caps(tmp_path):
    w, store, sent = worker_for(tmp_path)
    t = store.add("reminder", "اشرب مي", lang="ar", params={"topic": "اشرب مي"},
                  schedule={"type": "interval", "every_minutes": 60}, now=NOW - timedelta(hours=2))
    assert w.tick() is True
    cur = store.get(t.id)
    assert cur.status == "queued" and cur.runs == 1 and tm.parse_iso(cur.next_run_at) > tm.utc_now()
    assert sent[-1][1].startswith("⏰ تذكير: اشرب مي")
    with pytest.raises(tm.TaskError, match="daily_cap"):
        for _ in range(tm.DAILY_CREATE_CAP + 1):
            store.add("research", "spam", lang="en")
    w.daily_cap = 0
    assert w.tick() is False


def test_summarize_and_extract_facts_respect_provenance(tmp_path):
    w, store, sent = worker_for(tmp_path)
    assert find_source(w.library, "2210.03629").title.startswith("ReAct")
    s = store.add("summarize", "لخّصلي ورقة ReAct", lang="ar", params={"source": "ReAct"})
    w.tick()
    assert "ثقتي" in store.get(s.id).result
    e = store.add("extract_facts", "استخرج معلومات من ReAct", lang="ar", params={"source": "ReAct (2210.03629)"})
    w.tick()
    notes = w.notes.list(limit=50)
    assert len(notes) == 2 and all(n.cites for n in notes) and all(n.origin == "task" for n in notes)
    # a model-written source never makes facts count as evidence
    meta = w.library.add_text("My own summary of things", "This text was composed by an assistant about tools. " * 20,
                              source_kind="model_written")
    e2 = store.add("extract_facts", "facts", lang="en", params={"source": meta.id})
    w.notes.forget(notes[0].id), w.notes.forget(notes[1].id)
    w.tick()
    assert all(not n.cites for n in w.notes.list(limit=50))
    assert store.counter("facts") >= 2


def test_fetch_url_is_public_http_only_and_size_capped(tmp_path):
    with pytest.raises(tm.FetchRefused):
        tm.safe_fetch("file:///etc/passwd")
    with pytest.raises(tm.FetchRefused):
        tm.safe_fetch("http://127.0.0.1/admin")
    with pytest.raises(tm.FetchRefused):
        tm.safe_fetch("http://10.0.0.5/")
    page = "<html><head><title>Agents</title></head><body><p>" + "Agents plan and act with tools. " * 40 + "</p></body></html>"

    def handler(req):
        if req.url.path == "/big":
            return httpx.Response(200, content=b"x" * 3_000_000, headers={"content-type": "text/plain"})
        if req.url.path == "/hop":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/latest"})
        return httpx.Response(200, text=page, headers={"content-type": "text/html"})

    tr = httpx.MockTransport(handler)

    def resolve(host):
        if host.startswith("169.254"):
            raise tm.FetchRefused("private address")

    body, ctype, final = tm.safe_fetch("https://example.org/a", transport=tr, resolve=resolve)
    assert ctype == "text/html" and b"Agents" in body
    with pytest.raises(tm.FetchRefused, match="too large"):
        tm.safe_fetch("https://example.org/big", transport=tr, resolve=resolve)
    with pytest.raises(tm.FetchRefused):
        tm.safe_fetch("https://example.org/hop", transport=tr, resolve=resolve)
    w, store, sent = worker_for(tmp_path, fetch=lambda url: tm.safe_fetch(url, transport=tr, resolve=resolve))
    t = store.add("fetch_url", "ضيف https://example.org/a", lang="ar", params={"url": "https://example.org/a"})
    w.tick()
    added = [b for b in w.library.list() if b.source_kind == "url"]
    assert store.get(t.id).status == "done" and added and added[0].source_url == "https://example.org/a"


# ------------------------------------------------------------------ sync: Claude creates, the box runs

def test_task_created_in_claude_runs_on_the_box_and_the_result_comes_back(tmp_path):
    shared = DirBackend(tmp_path / "shared")
    pc_tasks = tm.TaskStore(tmp_path / "pc" / "tasks.sqlite3")
    pc = SyncedStore(shared, library=Library(tmp_path / "pc" / "books"), notes=Notes(tmp_path / "pc" / "n.sqlite3"),
                     state_dir=tmp_path / "pc" / "sync", device="pc", min_interval=0, tasks=pc_tasks)
    box_root = tmp_path / "box"
    box_root.mkdir()
    w, box_tasks, sent = worker_for(box_root)
    box = SyncedStore(shared, library=w.library, notes=w.notes, state_dir=box_root / "sync", device="box",
                      min_interval=0, tasks=box_tasks)
    w.sync = box
    t = pc_tasks.add("research", "قارن بين ReAct و Toolformer", lang="ar", created_by="claude", notify=False)
    pc.task_put(t)
    assert w.tick() is True                       # pulls the task, runs it, publishes the result
    assert box_tasks.get(t.id).status == "done"
    assert sent == []                             # notify=False: nothing pushed to Telegram
    pc.pull(force=True)
    seen = pc_tasks.get(t.id)
    assert seen.status == "done" and seen.result and seen.rev >= 2
    # a stale copy from the PC cannot roll the result back, but a cancel is sticky
    stale = tm.Task.from_dict(t.to_dict())
    stale.cancel_requested = True
    assert box_tasks.merge_remote(stale.to_dict()).status == "done"
    assert box_tasks.get(t.id).cancel_requested is True


# ------------------------------------------------------------------ Telegram

def tg(tmp_path):
    bot, api, model = make_bot(tmp_path, model=FakeLlm(route={"kind": "chat", "lang": "ar", "statement": ""}))
    bot.tasks = tm.TaskStore(tmp_path / "tasks.sqlite3")
    bot.audit = AuditLog(tmp_path / "audit.jsonl")
    return bot, api


def test_telegram_task_commands_and_natural_phrasing(tmp_path):
    bot, api = tg(tmp_path)
    bot.handle_update(upd(1, OWNER, "/task قارن بين ReAct و Toolformer"))
    ack = api.texts()[-1]
    assert "✅" in ack and "#" not in ack and len(ack) < 60          # one short line, no task id
    tid = bot.tasks.list(limit=1)[0].id
    assert bot.tasks.get(tid).status == "queued" and bot.tasks.get(tid).created_by == "telegram"
    bot.handle_update(upd(2, OWNER, "اعملي مهمة: ذكرني بكرا الساعة 9 أتصل بالبنك"))
    t2 = bot.tasks.list(limit=1)[0]
    assert t2.kind == "reminder" and t2.schedule and t2.schedule["type"] == "once"
    assert "بتوقيت القدس" in api.texts()[-1]
    bot.handle_update(upd(3, OWNER, "/tasks"))
    assert tid in api.texts()[-1]
    bot.handle_update(upd(4, OWNER, f"/task_status {tid}"))
    assert "بالدور" in api.texts()[-1]
    bot.handle_update(upd(5, OWNER, f"/task_cancel {tid}"))
    assert bot.tasks.get(tid).cancel_requested
    assert "task_add" in (tmp_path / "audit.jsonl").read_text()


def test_task_results_only_ever_go_to_the_owner(tmp_path, monkeypatch):
    bot, api = tg(tmp_path)
    t = bot.tasks.add("research", "xy", lang="ar", chat_id=99999)   # even a foreign chat id is ignored
    bot.push_task_message(t, "النتيجة", False)
    assert api.sent[-1][0] == OWNER["id"]


def test_voice_task_result_is_spoken_in_arabic(tmp_path, monkeypatch):
    from calibrated_assistant import telegram_bot as tb
    bot, api = tg(tmp_path)
    voices = []
    monkeypatch.setattr(tb, "synthesize", lambda text, dest, lang="ar", voice=None, **k:
                        voices.append((lang, voice)) or Path(dest).write_bytes(b"OggS"))
    t = bot.tasks.add("research", "قارن", lang="ar", voice=True)
    bot.push_task_message(t, "📌 خلصت المهمة", True)
    assert voices and voices[0][0] == "ar" and voices[0][1].startswith("ar-")


# ------------------------------------------------------------------ MCP

def test_mcp_task_tools(tmp_path):
    from tests.test_mcp_server import call, make
    d, svc = make(allow_write=True)
    svc.tasks = tm.TaskStore(tmp_path / "tasks.sqlite3")
    err, out, _ = call(d, "othman_task_add", {"request": "لخّصلي ورقة MemGPT كل يوم الساعة 9", "kind": "summarize",
                                              "source": "MemGPT"})
    assert not err and out["kind"] == "summarize" and out["schedule"] == {"type": "daily", "time": "09:00"}
    assert "sync is off" in out["note"]
    tid = out["id"]
    err, out, _ = call(d, "othman_task_list", {})
    assert not err and out["tasks"][0]["id"] == tid
    err, out, _ = call(d, "othman_task_status", {"id": tid})
    assert not err and out["steps"] and out["created_by"] == "claude"
    err, out, _ = call(d, "othman_task_cancel", {"id": tid})
    assert not err and out["cancel_requested"]
    err, out, _ = call(d, "othman_task_add", {"request": "x", "schedule": "whenever"})
    assert err
    d_http, svc2 = make(allow_write=False)
    svc2.tasks = svc.tasks
    names = {t["name"] for t in d_http.tools}
    assert "othman_task_list" in names and "othman_task_add" not in names and "othman_task_cancel" not in names
    err, out, _ = call(d_http, "othman_task_status", {"id": tid})
    assert not err
