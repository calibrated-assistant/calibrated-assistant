"""The public-data fetch tool: allowlist, GET-only, no secrets, timeouts/limits, and an audit log."""
import re
from pathlib import Path

import httpx
import pytest

from calibrated_assistant import webtool
from calibrated_assistant.webtool import ALLOWED_HOSTS, FetchError, PublicFetcher, check_url


def make(handler, **kw):
    seen = []

    def h(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return handler(req)

    kw.setdefault("sleep", lambda s: None)
    return PublicFetcher(transport=httpx.MockTransport(h), **kw), seen


def ok(_req):
    return httpx.Response(200, json={"hello": "world"})


def test_allowlist_is_public_data_hosts_only():
    assert {"api.coingecko.com", "api.open-meteo.com", "earthquake.usgs.gov", "api.github.com", "www.ecb.europa.eu",
            "wikimedia.org", "api.npmjs.org", "mempool.space",
            "en.wikipedia.org", "ar.wikipedia.org", "www.wikidata.org"} == set(ALLOWED_HOSTS)
    assert not any("qants" in h for h in ALLOWED_HOSTS), "stranger rule: the Mizan host is not on the fetch-tool allowlist"


@pytest.mark.parametrize("url", [
    "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd",
    "https://earthquake.usgs.gov/fdsnws/event/1/count?format=geojson",
    "https://mempool.space/api/blocks/tip/height",
])
def test_allowed_urls_pass(url):
    assert check_url(url) in ALLOWED_HOSTS


@pytest.mark.parametrize("url", [
    "http://api.coingecko.com/api/v3/ping",                      # not https
    "https://qants.fyi/v1/pool/2026-12-04",                      # the Mizan host is not on the fetch-tool allowlist
    "https://example.com/data",                                  # not on the list
    "https://api.coingecko.com.evil.com/x",                      # look-alike suffix
    "https://evil.com/api.coingecko.com",                        # allowed name only in the path
    "https://x.api.github.com/repos",                            # subdomain is not the allowlisted host
    "https://user:pw@api.github.com/repos",                      # credentials in URL
    "https://api.github.com@evil.com/repos",                     # userinfo trick
    "https://api.github.com:8443/repos",                         # odd port
    "https://api.github.com/repos#frag",                         # fragment
    "file:///etc/passwd", "ftp://api.github.com/x", "//api.github.com/x", "api.github.com/x", "",
])
def test_refused_urls(url):
    with pytest.raises(FetchError):
        check_url(url)


def test_refused_url_never_reaches_the_network_and_is_logged():
    f, seen = make(ok)
    with pytest.raises(FetchError):
        f.get("https://example.com/secret")
    assert seen == []
    assert f.log[0]["url"] == "https://example.com/secret" and f.log[0]["refused"] and f.log[0]["t"].endswith("Z")


def test_get_only_and_no_credentials_ever_sent(monkeypatch):
    # even if the environment holds tokens, the fetcher must not read or send them
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_should_never_be_sent")
    monkeypatch.setenv("CALIBRATED_ASSISTANT_GH_TOKEN", "ghp_should_never_be_sent")
    monkeypatch.setenv("MIZAN_API_KEY", "mzk_should_never_be_sent")
    f, seen = make(ok)
    assert f.get_json("https://api.github.com/repos/o/r/commits") == {"hello": "world"}
    req = seen[0]
    assert req.method == "GET"
    names = {k.lower() for k in req.headers}
    assert not names & {"authorization", "x-api-key", "cookie", "proxy-authorization"}
    assert "should_never_be_sent" not in str(dict(req.headers)) + str(req.url)
    assert req.headers["user-agent"].startswith("calibrated-assistant/")


def test_source_has_no_write_verbs_or_secret_reads():
    src = Path(webtool.__file__).read_text()
    assert not re.search(r"\.(post|put|patch|delete)\(", src, re.I)
    assert "os.environ" not in src and "getenv" not in src and "api_key" not in src.lower()


def test_log_records_url_timestamp_status_and_size():
    f, _ = make(ok)
    f.get("https://api.npmjs.org/downloads/point/last-day/webpack")
    e = f.log[0]
    assert e["url"].startswith("https://api.npmjs.org/") and e["status"] == 200 and e["ok"] and e["bytes"] > 0
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", e["t"])


def test_redirects_are_refused_not_followed():
    f, seen = make(lambda r: httpx.Response(302, headers={"location": "https://evil.com/"}))
    with pytest.raises(FetchError, match="redirect"):
        f.get("https://api.github.com/x")
    assert len(seen) == 1 and f.log[0]["ok"] is False


@pytest.mark.parametrize("status", [401, 403, 404, 429])
def test_error_statuses_fail_without_retry(status):
    f, seen = make(lambda r: httpx.Response(status))
    with pytest.raises(FetchError, match=str(status)):
        f.get("https://api.github.com/x")
    assert len(seen) == 1


def test_5xx_is_retried_once_then_succeeds():
    calls = []

    def h(r):
        calls.append(1)
        return httpx.Response(503) if len(calls) == 1 else httpx.Response(200, json={"a": 1})

    f, _ = make(h)
    assert f.get_json("https://api.github.com/x") == {"a": 1} and len(calls) == 2


def test_timeout_becomes_fetch_error():
    def h(r):
        raise httpx.ReadTimeout("slow")

    f, seen = make(h)
    with pytest.raises(FetchError, match="network error"):
        f.get("https://api.github.com/x")
    assert len(seen) == 2 and f.log[0]["ok"] is False  # one try + one retry


def test_timeout_value_is_configured():
    f, _ = make(ok, timeout=3.0)
    assert f._http.timeout.read == 3.0 and webtool.DEFAULT_TIMEOUT <= 15


def test_size_cap():
    f, _ = make(lambda r: httpx.Response(200, content=b"x" * 5000), max_bytes=1000)
    with pytest.raises(FetchError, match="larger"):
        f.get("https://api.github.com/x")


def test_budget_caps_fetches_per_question():
    f, _ = make(ok, budget=2)
    f.get("https://api.github.com/a")
    f.get("https://api.github.com/b")
    with pytest.raises(FetchError, match="budget"):
        f.get("https://api.github.com/c")
        f.get("https://api.github.com/d")


def test_invalid_json_is_a_fetch_error():
    f, _ = make(lambda r: httpx.Response(200, content=b"<html>"))
    with pytest.raises(FetchError, match="JSON"):
        f.get_json("https://api.github.com/x")
