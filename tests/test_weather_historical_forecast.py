"""Mizan daily weather questions resolved by the Open-Meteo Historical Forecast API (no network).

Since 2026-12-23 every Mizan weather question names https://historical-forecast-api.open-meteo.com/... as its
resolution source. That host had no reader in forecast.ADAPTERS, so each of those questions ended as
"no reader for the source host ..." -> IDK, with no fetch at all (25 of 25 weather questions, 23-31 Dec 2026).
"""
from datetime import datetime, timezone

import httpx
import pytest

from calibrated_assistant.brain import build_cognition
from calibrated_assistant.forecast import ADAPTERS, Unsupported, estimate
from calibrated_assistant.webtool import ALLOWED_HOSTS, PublicFetcher, check_url, FetchError

# The exact question and URL of mzpool-2026-12-31-02 (Tokyo, answered 2026-12-31 10:00 Jerusalem).
TOKYO_Q = ("Will the Open-Meteo historical-forecast daily maximum 2-metre temperature at 35.6762N, 139.6503E "
           "(Tokyo, Asia/Tokyo date 2027-01-01) be at least 8.7 degrees Celsius?")
TOKYO_URL = ("https://historical-forecast-api.open-meteo.com/v1/forecast?latitude=35.6762&longitude=139.6503"
             "&start_date=2027-01-01&end_date=2027-01-01&daily=temperature_2m_max&timezone=Asia/Tokyo")
NOW = datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc)   # 10:00 Jerusalem, when the daily run answers

CITIES = [  # (question id, lat, lon, tz, day, threshold) as published in the pools of 30 and 31 Dec 2026
    ("Berlin", 52.52, 13.41, "Europe/Berlin", "2027-01-01", 7.7),
    ("Tokyo", 35.6762, 139.6503, "Asia/Tokyo", "2027-01-01", 8.7),
    ("Sydney", -33.8688, 151.2093, "Australia/Sydney", "2027-01-01", 24.9),
    ("New York", 40.7128, -74.006, "America/New_York", "2027-01-01", 11.6),
    ("Sao Paulo", -23.5505, -46.6333, "America/Sao_Paulo", "2027-01-01", 32.2),
]


def fx(value, day="2027-01-01", status=200):
    calls = []

    def h(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        return httpx.Response(status, json={"daily": {"time": [day], "temperature_2m_max": [value]}})

    f = PublicFetcher(transport=httpx.MockTransport(h), sleep=lambda s: None)
    f.calls = calls
    return f


def city(name, lat, lon, tz, day, k):
    ns = "N" if lat >= 0 else "S"
    ew = "E" if lon >= 0 else "W"
    q = (f"Will the Open-Meteo historical-forecast daily maximum 2-metre temperature at {abs(lat)}{ns}, {abs(lon)}{ew} "
         f"({name}, {tz} date {day}) be at least {k} degrees Celsius?")
    url = (f"https://historical-forecast-api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
           f"&start_date={day}&end_date={day}&daily=temperature_2m_max&timezone={tz}")
    return q, url


def test_historical_forecast_host_has_a_reader():
    assert ADAPTERS.get("historical-forecast-api.open-meteo.com") is ADAPTERS["api.open-meteo.com"]


def test_tokyo_weather_question_gets_a_forecast_probability():
    f = fx(12.0)                                   # forecast well above 8.7
    est = estimate(TOKYO_Q, TOKYO_URL, f, now=NOW)
    assert est.p_yes > 0.9
    assert est.details["forecast"] == 12.0 and est.details["threshold"] == 8.7
    # prediction reads the live forecast endpoint, never the historical-forecast host that resolves the question
    assert len(f.calls) == 1
    assert f.calls[0].startswith("https://api.open-meteo.com/v1/forecast?")
    assert "latitude=35.6762" in f.calls[0] and "timezone=Asia/Tokyo" in f.calls[0]
    assert "start_date=2027-01-01" in f.calls[0]
    assert not any("historical-forecast" in c for c in f.calls)


def test_forecast_below_threshold_gives_low_probability():
    assert estimate(TOKYO_Q, TOKYO_URL, fx(5.0), now=NOW).p_yes < 0.1


@pytest.mark.parametrize("row", CITIES, ids=[c[0] for c in CITIES])
def test_every_pool_city_is_read(row):
    q, url = city(*row)
    est = estimate(q, url, fx(row[5] + 4.0), now=NOW)
    assert est.p_yes > 0.9 and est.details["threshold"] == row[5]


def test_historical_forecast_host_is_not_fetchable():
    # naming the source is enough; the host itself stays off the fetch allowlist
    assert "historical-forecast-api.open-meteo.com" not in ALLOWED_HOSTS
    with pytest.raises(FetchError):
        check_url(TOKYO_URL)


def test_bad_forecast_data_still_abstains():
    with pytest.raises(Unsupported, match="different day"):
        estimate(TOKYO_Q, TOKYO_URL, fx(12.0, day="2026-12-31"), now=NOW)
    with pytest.raises(Unsupported, match="no value"):
        estimate(TOKYO_Q, TOKYO_URL, fx(None), now=NOW)


def _brain(value, **kw):
    def make():
        return fx(value)
    return build_cognition(kw.pop("model"), None, fetcher_factory=make, now=NOW, **kw)


def test_brain_answers_the_weather_question_from_data(scripted):
    model = scripted()
    out = _brain(12.0, model=model).invoke({"statement": TOKYO_Q, "source": {"resolution_url": TOKYO_URL}})
    assert out["first_source"] == "data"
    assert out["final"]["answer"] == "yes" and out["final"]["confidence"] >= 0.55
    assert model.asked == []
    assert out["fetch_log"] and out["fetch_log"][0]["url"].startswith("https://api.open-meteo.com/v1/forecast?")


def test_brain_says_no_when_the_forecast_is_clearly_below(scripted):
    out = _brain(4.0, model=scripted()).invoke({"statement": TOKYO_Q, "source": {"resolution_url": TOKYO_URL}})
    assert out["first_source"] == "data" and out["final"]["answer"] == "no"


def test_brain_keeps_the_055_abstain_rule_when_the_forecast_is_on_the_line(scripted):
    out = _brain(8.7, model=scripted()).invoke({"statement": TOKYO_Q, "source": {"resolution_url": TOKYO_URL}})
    assert out["final"]["answer"] == "idk"          # p ~ 0.5: honest abstention, threshold unchanged
    assert any("abstain rule" in t for t in out["final"]["trace"])
