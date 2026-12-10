"""AI radar (continuous-learning addendum). No network: a fixed XML in tests/fixtures and httpx.MockTransport."""
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from calibrated_assistant import ai_radar as ar
from calibrated_assistant import learning as lm
from calibrated_assistant import skills as sk
from calibrated_assistant.books import PREPRINT_NOTE_AR, Library, format_book_answer, grounded_answer

FIXTURE = (Path(__file__).parent / "fixtures" / "arxiv_batch.xml").read_bytes()
NOW = datetime(2026, 12, 9, 1, 30, tzinfo=timezone.utc)


class Model:
    """Routine model stand-in: one JSON reply for all of today's papers."""
    name = "groq:test"
    is_stub = False

    def __init__(self, conflicts: dict | None = None):
        self.calls, self.conflicts = 0, conflicts or {}

    def complete_json(self, system, user, **kw):
        self.calls += 1
        ids = [p["id"] for p in json.loads(user)["papers"]]
        return json.dumps({"papers": [{"id": i, "idea_ar": f"فكرة {i}", "why_ar": "بتهمّنا للمعايرة",
                                       "test_ar": "منختبرها على البنك", "conflicts_with": self.conflicts.get(i, [])}
                                      for i in ids]})


def transport(calls: list, body: bytes = FIXTURE, status: int = 200, headers: dict | None = None):
    def handler(request: httpx.Request):
        calls.append(str(request.url))
        assert request.method == "GET" and "cookie" not in {k.lower() for k in request.headers}
        return httpx.Response(status, content=body, headers=headers or {})
    return httpx.MockTransport(handler)


def make(tmp_path, *, on=True, model=None, calls=None, body=FIXTURE, skills=None, daily_calls=None):
    calls = [] if calls is None else calls
    switch = lm.Switch(tmp_path / "learning_switch.json")
    switch.set(on)
    gaps = lm.GapStore(tmp_path / "learning.sqlite3")
    store = skills or sk.SkillStore(tmp_path / "skills", seeds=False)
    lib = Library(tmp_path / "books")
    slept = []
    fetcher = ar.ArxivFetcher(transport=transport(calls, body), sleep=slept.append)
    radar = ar.Radar(ar.RadarStore(tmp_path / "radar.sqlite3"), switch=switch, gaps=gaps, skills=store, library=lib,
                     model=model if model is not None else Model(), data_dir=tmp_path, fetcher=fetcher,
                     clock=lambda: NOW, daily_calls=daily_calls)
    return radar, calls, slept


# ---------------------------------------------------------------- scoring: whole words, once each, title doubled

def test_rag_inside_average_does_not_count():
    assert ar.score("On the Average Case", "the average is taken; leverage; cottage; moedas; agentless") == (0, [])


def test_whole_words_count_and_title_doubles():
    total, hit = ar.score("RAG for agents", "")
    assert set(hit) == {"rag", "agents"} and total == 1 * 2 + 3 * 2
    assert ar.score("x", "memory memory memory")[0] == 3          # counted once, not per repeat
    assert ar.score("Memory", "memory")[0] == 6                    # in the title: doubled (and not added twice)
    assert ar.score("x", "a vector store, CoT and MoE")[1] == ["cot", "moe", "vector"]


def test_our_topics_weigh_more():
    assert ar.score("x", "calibration")[0] > ar.score("x", "reasoning")[0]


# ---------------------------------------------------------------- the one allowed site

@pytest.mark.parametrize("url", [
    "https://arxiv.org/abs/2612.01001",                 # citation host: never fetched
    "http://export.arxiv.org/api/query?x=1",            # not https
    "https://export.arxiv.org:8443/api/query",          # not the default port
    "https://user:pw@export.arxiv.org/api/query",       # credentials
    "https://export.arxiv.org.evil.com/api/query",      # look-alike host
    "https://api.github.com/api/query",                 # another allowed-elsewhere host
    "https://export.arxiv.org/abs/2612.01001",          # not the query API
])
def test_other_sites_are_refused_before_any_network(url):
    calls = []
    f = ar.ArxivFetcher(transport=transport(calls), sleep=lambda s: None)
    with pytest.raises(ar.RadarError):
        f.get(url)
    assert calls == [] and f.log[-1]["refused"]


@pytest.mark.parametrize("location", ["https://evil.example/feed", "https://export.arxiv.org/api/query?y=2"])
def test_redirects_are_refused(location):
    calls = []
    f = ar.ArxivFetcher(transport=transport(calls, b"", 302, {"location": location}), sleep=lambda s: None)
    with pytest.raises(ar.RadarError, match="redirect refused"):
        f.get(ar.query_url())
    assert len(calls) == 1                                       # the redirect itself was not followed


def test_size_cap():
    f = ar.ArxivFetcher(transport=transport([], b"x" * 50), sleep=lambda s: None, max_bytes=10)
    with pytest.raises(ar.RadarError, match="larger"):
        f.get(ar.query_url())


def test_three_seconds_between_requests():
    t = [100.0]
    slept = []
    f = ar.ArxivFetcher(transport=transport([]), sleep=slept.append, monotonic=lambda: t[0])
    f.get(ar.query_url())
    t[0] += 1.0
    f.get(ar.query_url())
    assert slept and abs(slept[0] - 2.0) < 1e-9


# ---------------------------------------------------------------- safe XML and parsing

def test_xml_with_entity_is_refused():
    evil = b'<?xml version="1.0"?><!DOCTYPE f [<!ENTITY x "boom">]><feed xmlns="http://www.w3.org/2005/Atom">&x;</feed>'
    with pytest.raises(ar.RadarError, match="unsafe XML"):
        ar.parse_feed(evil)
    with pytest.raises(ar.RadarError):
        ar.parse_feed(b'<!ENTITY y SYSTEM "file:///etc/passwd">')


def test_title_with_colon_and_newlines_is_kept(tmp_path):
    p = next(p for p in ar.parse_feed(FIXTURE) if p.id == "2612.01001")
    assert p.title == "Calibrated Agents: Abstention under Uncertainty"
    radar, _, _ = make(tmp_path)
    radar.run_daily()
    meta = json.loads((tmp_path / "radar" / "papers" / "2612.01001.json").read_text(encoding="utf-8"))
    assert meta["title"] == p.title and meta["source_kind"] == "preprint" and meta["peer_reviewed"] is False
    assert any(b.title == p.title for b in radar.library.list())


def test_versions_are_deduplicated():
    papers = ar.parse_feed(FIXTURE)
    same = [p for p in papers if p.id == "2612.01001"]
    assert len(same) == 1 and same[0].version == 2 and "old version" not in same[0].title
    assert ar.split_id("http://arxiv.org/abs/2612.01001v12") == ("2612.01001", 12)


# ---------------------------------------------------------------- the batch window

def test_latest_batch_not_a_fixed_24_hours():
    batch, start = ar.latest_batch(ar.parse_feed(FIXTURE))
    ids = [p.id for p in batch]
    assert start == "2026-12-08T19:00:00Z"                       # Tuesday 14:00 US Eastern
    assert "2612.01004" not in ids                               # before the cut-off: the previous batch
    assert "2612.01003" not in ids                               # scored 0 (average != rag)
    assert ids[0] == "2612.01001" and len(ids) == 5


def test_weekend_maps_to_fridays_batch():
    sat = datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc)      # Saturday
    mon_morning = datetime(2026, 12, 14, 13, 0, tzinfo=timezone.utc)
    assert ar.batch_start(sat).weekday() == 4 and ar.batch_start(mon_morning).weekday() == 4


# ---------------------------------------------------------------- knowledge and calibration

def test_preprint_answer_is_capped_and_says_preliminary(tmp_path):
    lib = Library(tmp_path / "books")
    lib.add_text("Calibrated Agents", "Calibrated agents abstain when the Brier score of their past answers is high. "
                 * 3, origin="radar", source_kind="preprint", source_url="https://arxiv.org/abs/2612.01001")
    hits = lib.search("calibrated agents abstain Brier")
    assert hits and hits[0].basis == "preprint" and hits[0].url.endswith("2612.01001")

    class Sure:
        def complete_json(self, system, user, **kw):
            return json.dumps({"answer": "الوكلاء المعايَرين بيمتنعوا لما سجلهم ضعيف.", "confidence": 0.95,
                               "enough": True, "citations": [{"book_id": hits[0].book_id, "locator": hits[0].locator}]})
    r = grounded_answer(Sure(), "متى بيمتنع الوكيل؟", hits, threshold=0.55, cap=0.95, lang="ar")
    assert not r.idk and r.confidence <= 0.70
    assert r.answer.startswith(PREPRINT_NOTE_AR) and "https://arxiv.org/abs/2612.01001" in r.answer
    assert "70%" in format_book_answer("ar", r)


def test_calibration_threshold_and_cap_unchanged():
    from calibrated_assistant.config import Config
    c = Config()
    assert (c.idk_threshold, c.risky_cap) == (0.55, 0.95)


# ---------------------------------------------------------------- learning

def test_radar_skill_is_never_used_untested(tmp_path):
    radar, _, _ = make(tmp_path)
    r = radar.run_daily()
    assert r["did"] == "ran" and len(r["learned"]) == 3
    s = radar.skills.get("radar-2612.01001")
    assert s is not None and s.status != sk.TESTED and "preprint" in s.tags
    assert sk.context_for(radar.skills, "Calibrated Agents Abstention under Uncertainty") == ""
    assert "حسب بحث أولي" not in s.problem and any("بحث أولي" in x for x in s.steps)


def test_conflict_with_a_tested_skill_makes_a_gap_and_changes_nothing(tmp_path):
    store = sk.SkillStore(tmp_path / "skills", seeds=False)
    tested = sk.Skill(name="abstain-rule", problem="when to abstain", code="def f():\n    return 1\n")
    tested.tested_code_sha = sk._sha(tested.code)
    store.save(tested, keep_test=True)
    assert store.get("abstain-rule").status == sk.TESTED
    radar, _, _ = make(tmp_path, skills=store, model=Model({"2612.01001": ["abstain-rule"]}))
    radar.run_daily()
    gaps = radar.gaps.list(status="open")
    assert len(gaps) == 1 and gaps[0].source == "radar" and gaps[0].detail["arxiv"] == "2612.01001"
    assert store.get("radar-2612.01001") is None                 # no skill from the contradicting paper
    after = store.get("abstain-rule")
    assert after.status == sk.TESTED and after.code == tested.code


def test_daily_limit_three_and_one_request(tmp_path):
    radar, calls, _ = make(tmp_path)
    r1 = radar.run_daily()
    assert len(r1["learned"]) == 3 and len(calls) == 1 and radar.model.calls == 1
    r2 = radar.run_daily()
    assert r2["did"] == "already_ran" and len(calls) == 1         # no second request the same day
    radar.store._q("DELETE FROM counters WHERE name='runs'")      # even if the run marker is lost...
    assert radar.run_daily()["did"] == "fetch_failed" and len(calls) == 1   # ...the request limit holds
    assert radar.store.count("learned") == 3


def test_learning_off_stops_the_radar(tmp_path):
    radar, calls, _ = make(tmp_path, on=False)
    assert radar.run_daily() == {"did": "off", "text": ""} and calls == []


def test_model_budget_is_the_self_learning_budget(tmp_path):
    radar, _, _ = make(tmp_path, daily_calls=0)
    r = radar.run_daily()
    assert radar.model.calls == 0 and len(r["learned"]) == 3      # saved, but no summary beyond the limit
    assert "حد طلبات النموذج" in r["text"]


def test_digest_is_one_message_in_arabic_with_links(tmp_path):
    radar, _, _ = make(tmp_path)
    text = radar.run_daily()["text"]
    assert text.startswith("📡 رادار الذكاء الاصطناعي") and "…" not in text
    assert text.count("https://arxiv.org/abs/") == 3 and "70%" in text


def test_spaced_reviews(tmp_path):
    radar, _, _ = make(tmp_path)
    radar.run_daily()
    from datetime import timedelta
    assert radar.store.due_reviews(NOW + timedelta(days=2)) == []
    assert len(radar.store.due_reviews(NOW + timedelta(days=3))) == 3
    assert len(radar.store.due_reviews(NOW + timedelta(days=31))) == 9


def test_radar_command_is_read_only(tmp_path):
    radar, calls, _ = make(tmp_path)
    assert "لسا ما في دفعة" in radar.top_text()
    radar.run_daily()
    n_calls, n_model = len(calls), radar.model.calls
    text = radar.top_text()
    assert text.count("https://arxiv.org/abs/") == 5 and "النقاط" in text
    assert len(calls) == n_calls and radar.model.calls == n_model


def test_sources_rotate(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "MAX_LIBRARY_SOURCES", 2)
    radar, _, _ = make(tmp_path)
    radar.run_daily()
    assert len([b for b in radar.library.list() if b.source_kind == "preprint"]) == 2


# ---------------------------------------------------------------- the daily scheduled task

def test_daily_task_is_one_system_task(tmp_path):
    from calibrated_assistant import tasks as tm
    store = tm.TaskStore(tmp_path / "tasks.sqlite3")
    t = ar.ensure_daily_task(store)
    assert t.id == ar.TASK_ID and t.kind == "radar" and t.schedule == {"type": "daily", "time": ar.TASK_TIME}
    assert ar.ensure_daily_task(store).id == t.id and len(store.list(limit=50)) == 1
    with pytest.raises(tm.TaskError):                            # never offered to the owner or Claude
        store.add("radar", "run the radar", created_by="telegram")
    assert "radar" not in tm.KINDS


def test_worker_runs_radar_and_stays_quiet_when_skipped(tmp_path):
    from calibrated_assistant import tasks as tm
    from calibrated_assistant.taskrun import TaskWorker
    store = tm.TaskStore(tmp_path / "tasks.sqlite3")
    sent = []
    radar, _, _ = make(tmp_path, on=False)
    w = TaskWorker(store, model=None, send=lambda t, text, voice: sent.append(text), radar_fn=radar.run_task)
    t = store.add("radar", "radar", created_by="system")
    w.run_task(store.get(t.id))
    assert sent == []                                            # learning off: no message
    radar.switch.set(True)
    t2 = store.add("radar", "radar again", created_by="system")
    w.run_task(store.get(t2.id))
    assert len(sent) == 1 and "رادار الذكاء الاصطناعي" in sent[0]


# ---------------------------------------------------------------- Telegram: /radar and the 📡 button

def test_telegram_radar_command_and_button(tmp_path, monkeypatch):
    monkeypatch.setenv("OTHMAN_DATA_DIR", str(tmp_path / "data"))
    from test_telegram import OWNER, make_bot, upd
    from calibrated_assistant import ui
    bot, api, _ = make_bot(tmp_path / "bot")
    bot.handle_update(upd(1, OWNER, "/radar"))
    assert "مش مفعّل" in api.texts()[-1]
    radar, calls, _ = make(tmp_path / "r")
    radar.run_daily()
    n = len(calls)
    bot.radar = radar
    bot.handle_update(upd(2, OWNER, "/radar"))
    assert api.texts()[-1].count("https://arxiv.org/abs/") == 5 and len(calls) == n
    assert ("radar", "📡 رادار الذكاء الاصطناعي") in ui.TOOLS and ui.parse_callback("t|radar") == ("t", "radar")
    bot._tool(OWNER["id"], "radar", "ar")
    assert api.texts()[-1].startswith("📡 أعلى 5")
