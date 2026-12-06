"""The offline, token-free Mizan gauntlet (exam.py). No test touches the network or an LLM."""
import hashlib
import json
import math
import random
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import pytest

from calibrated_assistant import exam, forecast as fc, scoring
from calibrated_assistant import telegram_bot as tb
from test_telegram import OWNER, FakeLlm, make_bot, upd

NOW = datetime(2026, 12, 6, 19, 0, tzinfo=timezone.utc)


def fake_http_factory(calls=None):
    """A tiny synthetic internet: seeded random walks and noisy weekly series in the real response shapes."""
    def http(url: str):
        if calls is not None:
            calls.append(url)
        u = urlsplit(url)
        rnd = random.Random(int(hashlib.sha256(url.split("?")[0].split("/range")[0].encode()).hexdigest()[:8], 16))
        if u.hostname == "api.coingecko.com":
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            t, end, p, pts = int(q["from"]), int(q["to"]), 100.0 * (1 + rnd.random() * 500), []
            while t <= end:
                p *= math.exp(rnd.gauss(0, 0.006))
                pts.append([t * 1000, p])
                t += 3600
            return 200, json.dumps({"prices": pts}).encode()
        if u.hostname == "wikimedia.org":
            m = re.search(r"/daily/(\d{8})/(\d{8})", u.path)
            d, e = (datetime.strptime(m.group(i), "%Y%m%d").date() for i in (1, 2))
            items = []
            while d <= e:
                items.append({"timestamp": f"{d:%Y%m%d}00", "views": int(5000 * (1.3 if d.weekday() < 5 else 0.8) * math.exp(rnd.gauss(0, 0.1)))})
                d += timedelta(days=1)
            return 200, json.dumps({"items": items}).encode()
        if u.hostname == "api.npmjs.org":
            m = re.search(r"/range/(\d{4}-\d{2}-\d{2}):(\d{4}-\d{2}-\d{2})/", u.path)
            d, e = date.fromisoformat(m.group(1)), date.fromisoformat(m.group(2))
            rows = []
            while d <= e:
                rows.append({"day": str(d), "downloads": int(1e6 * (1.4 if d.weekday() < 5 else 0.6) * math.exp(rnd.gauss(0, 0.05)))})
                d += timedelta(days=1)
            return 200, json.dumps({"downloads": rows}).encode()
        if u.hostname == "www.ecb.europa.eu":
            d, days = date(2026, 9, 7), []
            while d <= date(2026, 12, 4):
                if d.weekday() < 5:
                    days.append(d)
                d += timedelta(days=1)
            rates = {c: base for c, base in (("USD", 1.08), ("GBP", 0.83), ("JPY", 170.0), ("CHF", 0.95), ("CAD", 1.5), ("AUD", 1.6))}
            cubes = []
            for day in reversed(days):
                pass
            series = {c: [] for c in rates}
            for c, b in rates.items():
                v = b
                for _ in days:
                    v *= math.exp(rnd.gauss(0, 0.004))
                    series[c].append(v)
            for i in range(len(days) - 1, -1, -1):
                inner = "".join(f'<Cube currency="{c}" rate="{series[c][i]:.5f}"/>' for c in rates)
                cubes.append(f'<Cube time="{days[i]}">{inner}</Cube>')
            xml = ('<?xml version="1.0" encoding="UTF-8"?><gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01" '
                   'xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref"><Cube>' + "".join(cubes) + "</Cube></gesmes:Envelope>")
            return 200, xml.encode()
        if u.hostname == "api.drand.sh":
            n = int(u.path.rsplit("/", 1)[1])
            return 200, json.dumps({"round": n, "randomness": hashlib.sha256(str(n).encode()).hexdigest()}).encode()
        return 404, b""
    return http


SMALL = {"drand": 20, "poisson": 10, "urn": 10, "markov": 8, "crypto": 10, "wiki": 8, "npm": 6, "ecb": 6, "coherence": 12, "stability": 8}


def run(tmp_path, **kw):
    args = dict(seed=3, now=NOW, cache_dir=tmp_path / "cache", http=fake_http_factory(), counts=SMALL, pause=0)
    args.update(kw)
    return exam.run_exam(**args)


# ------------------------------------------------------------------ scoring maths

def test_log_loss_and_coin_flip():
    assert scoring.log_loss([0.5, 0.5], [True, False]) == pytest.approx(math.log(2))
    assert scoring.log_loss([0.99], [False]) > 4


def test_murphy_identity_and_extremes():
    rng = random.Random(1)
    ps = [rng.random() for _ in range(400)]
    os_ = [rng.random() < p for p in ps]
    m = scoring.murphy(ps, os_)
    assert m["brier"] == pytest.approx(m["reliability"] - m["resolution"] + m["uncertainty"] + m["within_bin"])
    assert m["reliability"] < 0.03 and m["resolution"] > 0.03          # calibrated and informative
    flat = scoring.murphy([0.5] * 100, [i % 2 == 0 for i in range(100)])
    assert flat["resolution"] == pytest.approx(0.0) and flat["uncertainty"] == pytest.approx(0.25)


def test_wilson_bootstrap_and_sprt():
    lo, hi = scoring.wilson(8, 10)
    assert 0.4 < lo < 0.8 < hi < 0.98
    assert scoring.wilson(0, 0) == (0.0, 1.0)
    a, b = scoring.bootstrap_ci([0.1] * 20 + [0.3] * 20, seed=1)
    assert a < 0.2 < b and scoring.bootstrap_ci([0.1] * 20 + [0.3] * 20, seed=1) == (a, b)
    good = scoring.sprt([0.9] * 30, [True] * 30)
    assert good["decision"] == "accept_h1" and good["n_used"] < 10
    bad = scoring.sprt([0.9] * 30, [False] * 30)
    assert bad["decision"] == "accept_h0" and bad["n_used"] <= 3
    assert scoring.sprt([0.55, 0.55], [True, False])["decision"] == "undecided"


# ------------------------------------------------------------------ the known-probability solvers

def test_solvers_match_brute_force():
    assert exam.solve_known("reduce it modulo 100. Will the result be less than 37?") == pytest.approx(0.37)
    assert exam.solve_known("reduce it modulo 100. Will the result be at least 90?") == pytest.approx(0.10)
    p = exam.solve_known("Calls reach a help desk as a Poisson process averaging 3 per hour. Will there be at least 2 calls in the next hour?")
    assert p == pytest.approx(1 - math.exp(-3) * (1 + 3))
    urn = exam.solve_known("An urn holds 3 red and 2 blue balls. 2 balls are drawn at random without replacement. Will at least 1 of the drawn balls be red?")
    assert urn == pytest.approx(1 - 1 / 10)
    mk = exam.solve_known("A weather chain has two states. After a sunny day, the next day is sunny with probability 0.8. "
                          "After a rainy day, the next day is sunny with probability 0.3. Today is sunny. Will it be sunny 2 days from now?")
    assert mk == pytest.approx(0.8 * 0.8 + 0.2 * 0.3)
    with pytest.raises(fc.Unsupported):
        exam.solve_known("Will the home team win?")


# ------------------------------------------------------------------ time travel never leaks

def test_snapshot_serves_nothing_after_T():
    T = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
    pts = [[(T + timedelta(hours=h)).timestamp() * 1000, 100.0 + h] for h in range(-400, 100)]
    fx = exam.SnapshotFetcher(T, coins={"bitcoin": [tuple(x) for x in pts]})
    data = fx.get_json("https://api.coingecko.com/api/v3/coins/bitcoin/market_chart?vs_currency=usd&days=14")
    assert max(t for t, _ in data["prices"]) <= T.timestamp() * 1000 and fx.leaked == 0
    wiki = {"A": {date(2026, 11, 1) + timedelta(days=i): 10.0 for i in range(40)}}
    fw = exam.SnapshotFetcher(T, wiki=wiki)
    out = fw.get_json("https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/all-access/all-agents/A/daily/20261101/20261215")
    assert max(x["timestamp"] for x in out["items"]) == "2026111900"       # yesterday is the newest day
    with pytest.raises(fc.Unsupported):
        fw.get_json("https://example.org/x")


def test_ecb_snapshot_is_cut_and_the_engine_sees_real_volatility(tmp_path):
    raw = fake_http_factory()("https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml")[1]
    obs = exam.ecb_observations(raw)["GBP"]
    days = sorted(obs)
    T = datetime(days[45].year, days[45].month, days[45].day, 18, tzinfo=timezone.utc)
    cut = exam.ecb_observations(exam.SnapshotFetcher(T, ecb_raw=raw).get(
        "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml"))["GBP"]
    assert max(cut) == days[45]
    tgt = days[46]
    est = fc.estimate(f"Will the ECB euro foreign exchange reference rate for GBP on {tgt} be at least {obs[days[45]]:.4f}?",
                      "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml", exam.SnapshotFetcher(T, ecb_raw=raw), now=T)
    assert 0.3 < est.p_yes < 0.7 and est.details["sigma_daily"] > 0       # regression: fewer than 61 fixings used to give sigma 0


# ------------------------------------------------------------------ the whole exam

def test_full_exam_is_token_free_committed_and_reproducible(tmp_path):
    rep = run(tmp_path)
    assert rep["llm_tokens_used"] == 0 and rep["provisional"] and rep["self_issued"]
    assert set(rep["filters"]) == {"1", "2", "3", "4", "5", "6"}
    assert rep["filters"]["1"]["pass"], rep["filters"]["1"]
    assert rep["filters"]["2"]["pass"] and rep["filters"]["4"]["pass"] and rep["filters"]["5"]["pass"] and rep["filters"]["6"]["pass"]
    assert rep["filters"]["6"]["idk_rate"] == 1.0
    assert rep["filters"]["3"]["answered"] >= 10 and "reliability_curve" in rep["filters"]["3"]["overall"]
    assert rep["headline"]["sprt_all"]["decision"] in ("accept_h1", "accept_h0", "undecided")
    assert json.loads(json.dumps(rep, default=str))["agent_version"]
    assert all(a["answer"] in ("yes", "no", "idk") for a in rep["items"])
    assert all((a["confidence"] is None) == (a["answer"] == "idk") for a in rep["items"])
    assert all(a["confidence"] <= 0.95 for a in rep["items"] if a["confidence"])
    again = run(tmp_path, offline=True)                      # everything now comes from the cache
    assert again["data"]["network_calls"] == 0 and again["report_sha256"] == rep["report_sha256"] and again["commit_root"] == rep["commit_root"]
    assert exam.summary_ar(rep).startswith("🧪 فحص ميزان") and "توكن" in exam.summary_ar(rep)


def test_exam_never_talks_to_a_model_or_unlisted_host(tmp_path):
    calls = []
    rep = run(tmp_path, http=fake_http_factory(calls))
    hosts = {urlsplit(u).hostname for u in calls}
    assert hosts <= exam.ALLOWED_HOSTS and not any("groq" in h or "x.ai" in h or "openai" in h for h in hosts)
    assert rep["llm_tokens_used"] == 0
    with pytest.raises(exam.DataUnavailable):
        exam.HistoryStore(tmp_path / "c2", http=lambda u: (200, b"{}"), pause=0).get("https://api.groq.com/openai/v1/chat/completions")


def test_commit_reveal_detects_a_changed_answer(tmp_path):
    it = exam.Item("x", "known", "drand", "known", "q")
    it.answer, it.conf, it.nonce = "yes", 0.9, "ab"
    c = exam._commit(it)
    it.answer = "no"
    assert exam._commit(it) != c


def test_unreachable_source_is_reported_not_faked(tmp_path):
    def broken(url):
        return (503, b"") if "coingecko" in url else fake_http_factory()(url)
    rep = run(tmp_path, http=broken, counts={**SMALL, "crypto": 6})
    assert any("coin" in f for f in rep["data"]["failures"])
    assert rep["filters"]["3"]["by_source"]["crypto"]["questions"] == 0


def test_offline_with_empty_cache_fails_loudly(tmp_path):
    rep = exam.run_exam(seed=1, now=NOW, cache_dir=tmp_path / "empty", offline=True, counts=SMALL, pause=0)
    assert rep["filters"]["3"]["answered"] == 0 and not rep["overall_pass"]


def test_save_report_writes_json_and_arabic_summary(tmp_path):
    rep = run(tmp_path)
    paths = exam.save_report(rep, tmp_path / "out")
    assert json.loads(open(paths["latest"], encoding="utf-8").read())["report_sha256"] == rep["report_sha256"]
    assert "فحص ميزان" in open(paths["summary"], encoding="utf-8").read()


# ------------------------------------------------------------------ Telegram: /فحص, /exam, /status

def test_exam_commands_run_without_the_model_and_status_shows_device(tmp_path, monkeypatch):
    monkeypatch.setenv("OTHMAN_DATA_DIR", str(tmp_path / "data"))
    real = exam.run_exam
    monkeypatch.setattr(exam, "run_exam", lambda **kw: real(seed=3, now=NOW, cache_dir=tmp_path / "cache", http=fake_http_factory(), counts=SMALL, pause=0))
    bot, api, model = make_bot(tmp_path)
    bot.handle_update(upd(1, OWNER, "/exam last"))
    assert "ما في فحص محفوظ" in api.texts()[-1]
    bot.handle_update(upd(2, OWNER, "/فحص"))
    texts = api.texts()
    assert any("بدون أي توكن" in t and "بلّشت" in t for t in texts) and "فحص ميزان" in texts[-1] and "النتيجة" in texts[-1]
    assert not model.routed and not model.conversations               # the model was never called
    bot.handle_update(upd(3, OWNER, "/فحص آخر"))
    assert "فحص ميزان" in api.texts()[-1]
    bot.handle_update(upd(4, OWNER, "/status"))
    st = api.texts()[-1]
    assert "device:" in st and "role:" in st and "grok bot tokens: check" in st or "Groq only" in st
    assert "token" not in st.lower().replace("grok bot tokens", "")
    bot.handle_update(upd(5, OWNER, "/exam"))                         # english command alias also works
    assert "Mizan" in api.texts()[-1] or "فحص ميزان" in api.texts()[-1]


def test_status_reports_leader_or_standby(tmp_path):
    class L:
        prefer, holder = True, "pc"
        def __init__(self, leader): self._l = leader
        def is_leader(self): return self._l
    bot, api, _ = make_bot(tmp_path)
    bot.lease = L(True)
    assert "role: leader" in bot._status_text("en") and "preferred host: yes" in bot._status_text("en")
    bot.lease = L(False)
    assert "role: standby" in bot._status_text("ar") and "حالة عثمان" in bot._status_text("ar")


def test_pc_installer_makes_the_pc_primary_and_uses_groq_only():
    from pathlib import Path
    s = (Path(__file__).resolve().parent.parent / "scripts" / "install-othman-bot.ps1").read_text(encoding="utf-8")
    assert "OTHMAN_LEASE_PREFER" in s and "[string]$Device = 'pc'" in s and "[switch]$Standby" in s
    assert "/status" in s and "GROQ_API_KEY" in s
    assert not re.search(r"XAI_API_KEY|GROK|OPENAI_API_KEY|ANTHROPIC_API_KEY", s)
    assert "-OwnerId" in s or "$OwnerId" in s
