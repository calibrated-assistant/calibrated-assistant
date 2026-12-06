"""Forecaster: statistics, question parsing, and every source adapter against recorded-shape fixtures (no network)."""
import math
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from calibrated_assistant.forecast import (Empirical, Normal, Poisson, Unsupported, estimate, p_yes_from, parse_comparison,
                                           parse_when, sample_predictive, t_cdf)
from calibrated_assistant.webtool import FetchError, PublicFetcher

NOW = datetime(2026, 12, 4, 15, 10, tzinfo=timezone.utc)   # Friday 17:10 in Jerusalem


def fx(handler):
    calls = []

    def h(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        status, body = handler(str(req.url))
        if isinstance(body, (dict, list)):
            return httpx.Response(status, json=body)
        return httpx.Response(status, content=body if isinstance(body, bytes) else body.encode())

    f = PublicFetcher(transport=httpx.MockTransport(h), sleep=lambda s: None)
    f.calls = calls
    return f


# ---------------------------------------------------------------- statistics

def test_t_cdf_matches_tables():
    assert t_cdf(2.0, 5) == pytest.approx(0.949030, abs=1e-5)
    assert t_cdf(-1.0, 3) == pytest.approx(0.195501, abs=1e-5)
    assert t_cdf(0.0, 4) == pytest.approx(0.5)
    assert t_cdf(1.96, 10_000) == pytest.approx(0.975, abs=1e-3)


def test_poisson_and_empirical_and_normal():
    assert Poisson(3).p_ge(2) == pytest.approx(1 - math.exp(-3) * 4, abs=1e-9)
    assert Poisson(72).p_ge(72) == pytest.approx(0.53, abs=0.03)
    e = Empirical([1, 2, 3, 4])
    assert e.p_ge(3) == pytest.approx(3 / 6) and e.p_ge(100) == pytest.approx(1 / 6) and e.p_ge(0) == pytest.approx(5 / 6)
    assert Normal(10, 2).p_ge(10) == pytest.approx(0.5)


@pytest.mark.parametrize("text,expected", [
    ("Will x be at least 44 at 2026-12-05?", ("ge", 44.0)),
    ("Will the count be at least 5,500,000?", ("ge", 5_500_000.0)),
    ("Will it be at least 27.0 degrees?", ("ge", 27.0)),
    ("Will it be above 1.5?", ("gt", 1.5)), ("Will it be below $2?", ("lt", 2.0)), ("at most 3 times", ("le", 3.0)),
])
def test_parse_comparison(text, expected):
    assert parse_comparison(text) == expected


def test_parse_comparison_refuses_what_it_does_not_understand():
    with pytest.raises(Unsupported):
        parse_comparison("Will it rain tomorrow?")


def test_parse_when_handles_zones():
    assert parse_when("at 2026-12-05 09:00 GMT+2?") == datetime(2026, 12, 5, 7, 0, tzinfo=timezone.utc)
    assert parse_when("at 2026-11-28 00:00 UTC") == datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc)


def test_p_yes_from_operators_on_discrete_counts():
    e = Empirical([5, 6, 7, 8] * 5)
    assert p_yes_from(e, "ge", 7) == pytest.approx(11 / 22)
    assert p_yes_from(e, "gt", 7) == pytest.approx(6 / 22)          # more than 7 == at least 8 for counts
    assert p_yes_from(e, "lt", 7) == pytest.approx(1 - 11 / 22)
    assert p_yes_from(e, "le", 7) == pytest.approx(1 - 6 / 22)


def test_sample_predictive_is_wider_than_the_samples_and_needs_three():
    d = sample_predictive([100.0, 102.0, 98.0, 101.0], discrete=False)
    assert d.df == 3 and d.scale > 1.8
    with pytest.raises(Unsupported):
        sample_predictive([1.0, 2.0], discrete=False)


# ---------------------------------------------------------------- CoinGecko

LTC_Q = "Will the CoinGecko Litecoin to USD price be at least {k} at 2026-12-05 09:00 GMT+2?"
LTC_URL = "https://api.coingecko.com/api/v3/coins/litecoin/market_chart/range?vs_currency=usd&from=1796450400&to=1796454000"


def cg_chart(spot=38.78, n=336, age_min=5, hourly_move=0.006):
    end = NOW - timedelta(minutes=age_min)
    pts = []
    for i in range(n):
        ts = end - timedelta(hours=n - 1 - i)
        pts.append([int(ts.timestamp() * 1000), spot * (1 + hourly_move if (n - 1 - i) % 2 else 1.0)])
    return {"prices": pts}


def test_coingecko_far_threshold_is_a_confident_no_and_far_below_is_yes():
    f = fx(lambda u: (200, cg_chart()))
    far = estimate(LTC_Q.format(k=44), LTC_URL, f, now=NOW)
    assert far.p_yes < 0.01 and "CoinGecko litecoin/usd" in far.summary
    low = estimate(LTC_Q.format(k=30), LTC_URL, f, now=NOW)
    assert low.p_yes > 0.99
    # it asked for the public market_chart of the coin named in the question, nothing else
    assert f.calls[0] == "https://api.coingecko.com/api/v3/coins/litecoin/market_chart?vs_currency=usd&days=14"


def test_coingecko_threshold_at_spot_is_a_coin_flip():
    f = fx(lambda u: (200, cg_chart()))
    est = estimate(LTC_Q.format(k=38.78), LTC_URL, f, now=NOW)
    assert 0.35 < est.p_yes < 0.65


def test_coingecko_stale_short_or_past_target_is_unsupported():
    with pytest.raises(Unsupported, match="stale"):
        estimate(LTC_Q.format(k=44), LTC_URL, fx(lambda u: (200, cg_chart(age_min=300))), now=NOW)
    with pytest.raises(Unsupported, match="history"):
        estimate(LTC_Q.format(k=44), LTC_URL, fx(lambda u: (200, cg_chart(n=20))), now=NOW)
    with pytest.raises(Unsupported, match="passed"):
        estimate(LTC_Q.format(k=44), LTC_URL, fx(lambda u: (200, cg_chart())), now=NOW + timedelta(days=2))


def test_coingecko_rejects_unsafe_coin_ids():
    bad = "https://api.coingecko.com/api/v3/coins/lite%2Fcoin;rm/market_chart/range?vs_currency=usd"
    with pytest.raises(Unsupported):
        estimate(LTC_Q.format(k=44), bad, fx(lambda u: (200, cg_chart())), now=NOW)


def test_coingecko_simple_price_url_also_works():
    url = "https://api.coingecko.com/api/v3/simple/price?ids=ethereum&vs_currencies=usd&include_last_updated_at=true"
    est = estimate("Will the CoinGecko Ethereum to USD price be at least 1000 at 2026-12-05 09:00 GMT+2?", url,
                   fx(lambda u: (200, cg_chart(spot=1670))), now=NOW)
    assert est.p_yes > 0.99


# ---------------------------------------------------------------- Open-Meteo

OM_Q = ("Will the Open-Meteo archive daily maximum 2-metre temperature at 23.5505S, 46.6333W (Sao Paulo, "
        "America/Sao_Paulo date 2026-12-05) be at least {k} degrees Celsius?")
OM_URL = ("https://archive-api.open-meteo.com/v1/archive?latitude=-23.5505&longitude=-46.6333&start_date=2026-12-05"
          "&end_date=2026-12-05&daily=temperature_2m_max&timezone=America/Sao_Paulo")


def om(val, day="2026-12-05"):
    return {"daily": {"time": [day], "temperature_2m_max": [val]}}


def test_open_meteo_forecast_with_error_spread():
    f = fx(lambda u: (200, om(30.1)))
    hi = estimate(OM_Q.format(k="27.0"), OM_URL, f, now=NOW)
    assert 0.90 < hi.p_yes < 0.97                      # 3.1 C above with a ~2 C spread: likely, not certain
    assert estimate(OM_Q.format(k="27.0"), OM_URL, fx(lambda u: (200, om(27.0))), now=NOW).p_yes == pytest.approx(0.5, abs=0.01)
    assert estimate(OM_Q.format(k="27.0"), OM_URL, fx(lambda u: (200, om(22.0))), now=NOW).p_yes < 0.05
    # it used the FORECAST endpoint for prediction, never the archive that will resolve the question
    assert f.calls[0].startswith("https://api.open-meteo.com/v1/forecast?") and "archive" not in f.calls[0]


def test_open_meteo_wrong_day_missing_value_and_far_lead():
    with pytest.raises(Unsupported, match="different day"):
        estimate(OM_Q.format(k="27.0"), OM_URL, fx(lambda u: (200, om(30, day="2026-12-04"))), now=NOW)
    with pytest.raises(Unsupported, match="no value"):
        estimate(OM_Q.format(k="27.0"), OM_URL, fx(lambda u: (200, om(None))), now=NOW)
    with pytest.raises(Unsupported, match="lead"):
        estimate(OM_Q.format(k="27.0"), OM_URL, fx(lambda u: (200, om(30))), now=NOW - timedelta(days=20))


# ---------------------------------------------------------------- USGS

USGS_Q = ("Will the USGS catalog count at least {k} earthquakes of magnitude 4.5 or more with event time in "
          "[2026-12-05T00:00:00Z, 2026-12-06T00:00:00Z)?")
USGS_URL = ("https://earthquake.usgs.gov/fdsnws/event/1/count?format=geojson&starttime=2026-12-05T00:00:00.000Z"
            "&endtime=2026-12-06T00:00:00.000Z&minmagnitude=4.5")


def usgs_csv():
    start = date(2026, 12, 4) - timedelta(days=45)
    rows = ["time,latitude,longitude,depth,mag"]
    for i in range(45):
        d = start + timedelta(days=i)
        for j in range(5 + i % 4):                       # 5..8 events a day
            rows.append(f"{d}T0{j}:10:00.000Z,1,1,10,4.{6 + j % 3}")
    rows.append(f"{start}T09:00:00.000Z,1,1,10,3.9")      # below the magnitude floor: must be ignored
    return "\n".join(rows)


def test_usgs_empirical_daily_rate():
    f = fx(lambda u: (200, usgs_csv()))
    assert estimate(USGS_Q.format(k=11), USGS_URL, f, now=NOW).p_yes == pytest.approx(1 / 47)
    assert estimate(USGS_Q.format(k=3), USGS_URL, f, now=NOW).p_yes == pytest.approx(46 / 47)
    mid = estimate(USGS_Q.format(k=7), USGS_URL, f, now=NOW)
    assert 0.3 < mid.p_yes < 0.7
    assert "minmagnitude=4.5" in f.calls[0] and "earthquake.usgs.gov/fdsnws/event/1/query" in f.calls[0]


def test_usgs_refuses_started_window_or_odd_window():
    with pytest.raises(Unsupported, match="already started"):
        estimate(USGS_Q.format(k=11), USGS_URL, fx(lambda u: (200, usgs_csv())), now=NOW + timedelta(days=2))
    bad = USGS_URL.replace("2026-12-06", "2026-12-08")
    with pytest.raises(Unsupported, match="one-day"):
        estimate(USGS_Q.format(k=11), bad, fx(lambda u: (200, usgs_csv())), now=NOW)


# ---------------------------------------------------------------- GitHub

GH_Q = ("Will the GitHub commits API list at least {k} default-branch commits on home-assistant/core with committer date "
        "in [2026-12-05T00:00:00Z, 2026-12-06T00:00:00Z)?")
GH_URL = ("https://api.github.com/repos/home-assistant/core/commits?since=2026-12-05T00:00:00Z&until=2026-12-06T00:00:00Z&per_page=100")


def gh_handler(counts):
    def h(url):
        since = url.split("since=")[1][:10]
        page = int(url.split("&page=")[1])
        n = counts[since]
        day = since
        items = [{"commit": {"committer": {"date": f"{day}T10:00:00Z"}}} for _ in range(n)]
        items.append({"commit": {"committer": {"date": "2025-01-01T00:00:00Z"}}})  # outside the window: not counted
        chunk = items[(page - 1) * 100: page * 100]
        return 200, chunk
    return h


def test_github_same_weekday_samples_with_paging():
    counts = {"2026-11-28": 50, "2026-11-21": 52, "2026-11-14": 48, "2026-11-07": 120}   # one window needs 2 pages
    f = fx(gh_handler(counts))
    est = estimate(GH_Q.format(k=45), GH_URL, f, now=NOW)
    assert est.details["samples"] == [50, 52, 48, 120] and not est.details["truncated"]
    assert any("page=2" in c for c in f.calls) and all(c.startswith("https://api.github.com/repos/home-assistant/core/commits?") for c in f.calls)
    steady = fx(gh_handler({k: 50 for k in counts}))
    assert estimate(GH_Q.format(k=45), GH_URL, steady, now=NOW).p_yes > 0.6
    assert estimate(GH_Q.format(k=500), GH_URL, steady, now=NOW).p_yes < 0.01


def test_github_rate_limit_means_fetch_error_not_a_guess():
    with pytest.raises(FetchError, match="403"):
        estimate(GH_Q.format(k=45), GH_URL, fx(lambda u: (403, {"message": "rate limit"})), now=NOW)


def test_github_rejects_odd_urls():
    with pytest.raises(Unsupported):
        estimate(GH_Q.format(k=45), "https://api.github.com/user/emails", fx(lambda u: (200, [])), now=NOW)


# ---------------------------------------------------------------- npm and Wikipedia

NPM_Q = "Will npm registry downloads of the webpack package on 2026-12-05 be at least {k}?"
NPM_URL = "https://api.npmjs.org/downloads/point/2026-12-05:2026-12-05/webpack"


def npm_series():
    rows = []
    end = date(2026, 12, 2)
    for i in range(42):
        d = end - timedelta(days=41 - i)
        rows.append({"day": str(d), "downloads": 5_400_000 + (d.day % 3) * 100_000 if d.weekday() == 5 else 13_000_000})
    return {"downloads": rows}


def test_npm_uses_same_weekday_history():
    f = fx(lambda u: (200, npm_series()))
    assert "downloads/range/2026-10-22:2026-12-02/webpack" in f.calls[0] if f.calls else True
    hi = estimate(NPM_Q.format(k=4_000_000), NPM_URL, f, now=NOW)
    assert hi.p_yes > 0.97
    near = estimate(NPM_Q.format(k=5_500_000), NPM_URL, f, now=NOW)
    assert 0.2 < near.p_yes < 0.8
    assert all(s < 6_000_000 for s in near.details["samples"])       # Saturdays only, not the 13M weekdays
    assert "downloads/range/2026-10-22:2026-12-02/webpack" in f.calls[0]


def test_npm_rejects_bad_package_and_past_day():
    with pytest.raises(Unsupported):
        estimate(NPM_Q.format(k=1), "https://api.npmjs.org/downloads/point/2026-12-05:2026-12-05/web%20pack;x", fx(lambda u: (200, npm_series())), now=NOW)
    with pytest.raises(Unsupported, match="future"):
        estimate(NPM_Q.format(k=1), NPM_URL, fx(lambda u: (200, npm_series())), now=NOW + timedelta(days=3))


WIKI_Q = "Will the English Wikipedia article ChatGPT have at least {k} all-access all-agents pageviews on 2026-12-05?"
WIKI_URL = "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/all-access/all-agents/ChatGPT/daily/20261205/20261205"


def test_wikipedia_pageviews_same_weekday():
    items = []
    for i in range(42):
        d = date(2026, 12, 3) - timedelta(days=41 - i)
        items.append({"timestamp": d.strftime("%Y%m%d") + "00", "views": 60_000 + (d.day % 3) * 500 if d.weekday() == 5 else 90_000})
    f = fx(lambda u: (200, {"items": items}))
    assert estimate(WIKI_Q.format(k=40_000), WIKI_URL, f, now=NOW).p_yes > 0.97
    assert estimate(WIKI_Q.format(k=200_000), WIKI_URL, f, now=NOW).p_yes < 0.03
    assert f.calls[0].startswith("https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/all-access/all-agents/ChatGPT/daily/")


# ---------------------------------------------------------------- ECB and mempool.space

ECB_Q = "Will the ECB euro foreign-exchange reference rate for AUD on 2026-12-04 be at least {k} Australian dollars per euro?"
ECB_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml"


def ecb_xml(spot=1.64, doctype=""):
    days, d = [], date(2026, 12, 3)
    while len(days) < 62:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    cubes = ""
    for i, d in enumerate(days):                      # newest first, like the real feed
        rate = spot * (1.003 if i % 2 else 1.0)
        cubes += f'<Cube time="{d}"><Cube currency="USD" rate="1.1"/><Cube currency="AUD" rate="{rate:.5f}"/></Cube>'
    return (f'{doctype}<gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01" '
            f'xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref"><Cube>{cubes}</Cube></gesmes:Envelope>')


def test_ecb_fx_random_walk():
    f = fx(lambda u: (200, ecb_xml()))
    assert estimate(ECB_Q.format(k="1.80"), ECB_URL, f, now=NOW).p_yes < 0.01
    assert estimate(ECB_Q.format(k="1.50"), ECB_URL, f, now=NOW).p_yes > 0.99
    assert estimate(ECB_Q.format(k="1.6400"), ECB_URL, f, now=NOW).details["business_days"] == 1
    assert f.calls[0] == ECB_URL


def test_ecb_refuses_weekend_published_day_and_xml_tricks():
    with pytest.raises(Unsupported, match="weekend"):
        estimate(ECB_Q.replace("2026-12-04", "2026-12-05").format(k=1), ECB_URL, fx(lambda u: (200, ecb_xml())), now=NOW)
    with pytest.raises(Unsupported, match="already published"):
        estimate(ECB_Q.replace("2026-12-04", "2026-12-03").format(k=1), ECB_URL, fx(lambda u: (200, ecb_xml())), now=NOW)
    bomb = '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]>'
    with pytest.raises(Unsupported, match="XML"):
        estimate(ECB_Q.format(k=1), ECB_URL, fx(lambda u: (200, ecb_xml(doctype=bomb))), now=NOW)


MEMPOOL_Q = ("Will the Bitcoin mainnet chain add at least {k} blocks between 2026-12-05 09:00 and 2026-12-05 21:00 GMT+2, "
             "measured as the mempool.space block height?")
MEMPOOL_URL = "https://mempool.space/api/v1/mining/blocks/timestamp/1796450400"


def test_mempool_poisson_block_count():
    f = fx(lambda u: (200, {"timeAvg": 600000}))
    assert estimate(MEMPOOL_Q.format(k=72), MEMPOOL_URL, f, now=NOW).p_yes == pytest.approx(0.53, abs=0.03)
    assert estimate(MEMPOOL_Q.format(k=40), MEMPOOL_URL, f, now=NOW).p_yes > 0.99
    slow = fx(lambda u: (200, {"timeAvg": 641893}))
    assert estimate(MEMPOOL_Q.format(k=72), MEMPOOL_URL, slow, now=NOW).p_yes < 0.4
    assert f.calls[0] == "https://mempool.space/api/v1/difficulty-adjustment"


# ---------------------------------------------------------------- dispatch

def test_unknown_source_host_is_unsupported_and_makes_no_request():
    f = fx(lambda u: (200, {}))
    for url in ("https://example.com/x", "https://qants.fyi/v1/pool/2026-12-04", ""):
        with pytest.raises(Unsupported, match="no reader"):
            estimate("Will x be at least 1?", url, f, now=NOW)
    assert f.calls == []


def test_unexpected_data_shape_is_unsupported_not_a_crash():
    with pytest.raises(Unsupported):
        estimate(OM_Q.format(k="27.0"), OM_URL, fx(lambda u: (200, {"daily": "oops"})), now=NOW)
    with pytest.raises(Unsupported):
        estimate(MEMPOOL_Q.format(k=72), MEMPOOL_URL, fx(lambda u: (200, {"nope": 1})), now=NOW)


# ------------------------------------------------------------------ compound questions: A and B, A or B

def test_split_compound_shapes():
    from calibrated_assistant.forecast import Unsupported, split_compound
    k, parts = split_compound("Will the CoinGecko USD price of ethereum be at least 2347 at 2026-10-24 23:00 GMT+2 and less than 2387?")
    assert k == "and" and parts[0].endswith("at least 2347 at 2026-10-24 23:00 GMT+2?") and "less than 2387" in parts[1]
    assert "at least" not in parts[1] and "2026-10-24 23:00 GMT+2" in parts[1]
    k, parts = split_compound("Will A be at least 3 on 2026-01-02 and will B be at least 4 on 2026-01-03?")
    assert parts == ["Will A be at least 3 on 2026-01-02?", "Will B be at least 4 on 2026-01-03?"]
    assert split_compound("Will X be at least 3 on 2026-01-01?") is None
    import pytest
    with pytest.raises(Unsupported):
        split_compound("Will X be above 1 and above 2 or below 0?")


def test_combine_never_exceeds_the_smallest_part():
    from calibrated_assistant.forecast import _combine
    p, _ = _combine("and", [("ge", 10, 0.8), ("lt", 20, 0.7)], True)        # interval: 0.8 + 0.7 - 1
    assert abs(p - 0.5) < 1e-9 and p <= 0.7
    assert _combine("and", [("ge", 10, 0.8), ("ge", 20, 0.3)], True)[0] == 0.3          # the stricter bound
    assert _combine("and", [("ge", 30, 0.2), ("lt", 20, 0.3)], True)[0] == 0.0          # empty interval
    p, how = _combine("and", [("ge", 1, 0.8), ("ge", 2, 0.5)], False)
    assert abs(p - 0.4) < 1e-9 and "independent" in how
    assert _combine("or", [("ge", 10, 0.8), ("ge", 20, 0.3)], True)[0] == 0.8
    assert abs(_combine("or", [("ge", 1, 0.5), ("ge", 2, 0.5)], False)[0] - 0.75) < 1e-9
    assert abs(_combine("or", [("gt", 50, 0.2), ("lt", 10, 0.1)], True)[0] - 0.3) < 1e-9


def test_compound_question_uses_both_clauses_end_to_end():
    from datetime import datetime, timezone, timedelta
    from calibrated_assistant import exam, forecast as fc
    T = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
    pts = [((T - timedelta(hours=h)).timestamp() * 1000, 100.0 * (1 + 0.002 * ((h * 7919) % 13 - 6))) for h in range(300, -1, -1)]
    fx = lambda: exam.SnapshotFetcher(T, coins={"bitcoin": pts})
    url = "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd"
    a = fc.estimate("Will the CoinGecko USD price of bitcoin be at least 99 at 2026-11-21 14:00 GMT+2?", url, fx(), now=T).p_yes
    b = fc.estimate("Will the CoinGecko USD price of bitcoin be at least 101 at 2026-11-21 14:00 GMT+2?", url, fx(), now=T).p_yes
    both = fc.estimate("Will the CoinGecko USD price of bitcoin be at least 99 at 2026-11-21 14:00 GMT+2 and less than 101?", url, fx(), now=T)
    assert both.model == "compound" and abs(both.p_yes - (a - b)) < 1e-9 and both.p_yes <= min(a, 1 - b)
