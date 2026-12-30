"""MODULE 4c - PUBLIC-DATA FETCH TOOL (read-only eyes for the planner).

Pool questions name the public source that will decide them (CoinGecko, Open-Meteo, USGS...).
Before this tool the assistant had no web access and could only say "I don't know" about the
future. This is the smallest safe way to give it eyes:

  * HTTP GET only. No other verb exists in this file.
  * https only, default port only, no credentials in URLs, no redirects followed.
  * A fixed ALLOWLIST of public hosts, plus only the hosts the owner names (OTHMAN_EXTRA_SITES or sites.json).
    Anything else is refused *before* any network call.
  * No API keys, no cookies, no Authorization header, ever (we never read environment secrets here).
    Anything a stranger could not fetch anonymously is out of reach by design.
  * A timeout, a response-size cap and a per-question fetch budget.
  * Every fetch (allowed or refused) is logged with URL, timestamp, status and size, and the log
    is saved into the run artifacts so a human can audit exactly what the assistant looked at.

It reads *current public data* (prices, forecasts, recent counts). It never reads the resolver's
evidence or the question bank. The only Mizan endpoints it may involve are the public pool and /v1/check;
the Mizan host is not on this tool's allowlist.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx

# Public hosts only. Each entry is exact (no wildcards, no subdomain matching).
ALLOWED_HOSTS = frozenset({
    "api.coingecko.com",       # crypto prices (public tier, no key)
    "api.open-meteo.com",      # weather forecast (free, no key)
    "earthquake.usgs.gov",     # USGS earthquake catalog
    "api.github.com",          # public repos, anonymous (60 requests/hour)
    "www.ecb.europa.eu",       # ECB euro reference rates (XML)
    "wikimedia.org",           # Wikipedia pageviews REST API
    "api.npmjs.org",           # npm download counts
    "mempool.space",           # Bitcoin block data
    "en.wikipedia.org",        # encyclopedia search + intros (web_eyes, 30 Dec 2026)
    "ar.wikipedia.org",        # Arabic Wikipedia (web_eyes)
    "www.wikidata.org",        # structured facts about entities (web_eyes)
})

from .sites import allowed_hosts, extra_hosts, rejected_extra_hosts, valid_extra_host  # noqa: E402,F401

USER_AGENT = "calibrated-assistant/0.3 (+https://github.com/calibrated-assistant/calibrated-assistant; read-only public data)"
DEFAULT_TIMEOUT = 10.0
DEFAULT_MAX_BYTES = 3_000_000
DEFAULT_BUDGET = 16          # max fetches per fetcher (we make one fetcher per question)


class FetchError(RuntimeError):
    """A fetch was refused or failed. The caller falls back to IDK."""


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def check_url(url: str) -> str:
    """Return the host if `url` is allowed, else raise FetchError. Pure: no network."""
    try:
        p = urlsplit(url)
    except ValueError as e:
        raise FetchError(f"malformed URL: {e}") from e
    if p.scheme != "https":
        raise FetchError("only https is allowed")
    if p.username or p.password or "@" in (p.netloc or ""):
        raise FetchError("credentials in URLs are not allowed")
    if p.port not in (None, 443):
        raise FetchError("only the default port is allowed")
    if p.fragment:
        raise FetchError("fragments are not allowed")
    host = (p.hostname or "").lower()
    if host not in ALLOWED_HOSTS and host not in extra_hosts():
        raise FetchError(f"host not on the allowlist: {host or '?'}")
    return host


class PublicFetcher:
    """GET-only client over the allowlist. `log` is the audit trail (list of dicts)."""

    def __init__(self, *, timeout: float = DEFAULT_TIMEOUT, max_bytes: int = DEFAULT_MAX_BYTES,
                 budget: int = DEFAULT_BUDGET, retries: int = 1, backoff: float = 1.0,
                 transport: httpx.BaseTransport | None = None, sleep=time.sleep):
        self.timeout, self.max_bytes, self.budget = timeout, max_bytes, budget
        self.retries, self.backoff, self._sleep = retries, backoff, sleep
        self.log: list[dict] = []
        # follow_redirects=False: a redirect could leave the allowlist, so it counts as a failure.
        self._http = httpx.Client(timeout=timeout, transport=transport, follow_redirects=False,
                                  headers={"User-Agent": USER_AGENT, "Accept": "application/json, text/csv, application/xml, text/xml, */*;q=0.1"})

    def close(self) -> None:
        self._http.close()

    def _record(self, entry: dict) -> dict:
        self.log.append(entry)
        return entry

    def get(self, url: str) -> bytes:
        entry = self._record({"method": "GET", "url": url, "t": _utc_iso()})
        try:
            check_url(url)
        except FetchError as e:
            entry.update(ok=False, error=str(e), refused=True)
            raise
        if sum(1 for e in self.log if not e.get("refused")) > self.budget:
            entry.update(ok=False, error="fetch budget exhausted", refused=True)
            raise FetchError("fetch budget exhausted for this question")
        last = ""
        t0 = time.monotonic()
        for attempt in range(self.retries + 1):
            try:
                with self._http.stream("GET", url) as r:
                    entry["status"] = r.status_code
                    if 300 <= r.status_code < 400:
                        raise FetchError(f"redirect refused (HTTP {r.status_code})")
                    if r.status_code in (500, 502, 503, 504) and attempt < self.retries:
                        last = f"HTTP {r.status_code}"
                        self._sleep(self.backoff * (attempt + 1))
                        continue
                    if r.status_code != 200:
                        raise FetchError(f"HTTP {r.status_code}")
                    buf = bytearray()
                    for chunk in r.iter_bytes():
                        buf += chunk
                        if len(buf) > self.max_bytes:
                            raise FetchError(f"response larger than {self.max_bytes} bytes")
                    entry.update(ok=True, bytes=len(buf), ms=int((time.monotonic() - t0) * 1000))
                    return bytes(buf)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last = f"{type(e).__name__}"
                if attempt < self.retries:
                    self._sleep(self.backoff * (attempt + 1))
                    continue
                entry.update(ok=False, error=last)
                raise FetchError(f"network error: {last}") from e
            except FetchError as e:
                entry.update(ok=False, error=str(e))
                raise
        entry.update(ok=False, error=last or "failed")
        raise FetchError(last or "failed")

    def get_text(self, url: str) -> str:
        return self.get(url).decode("utf-8", errors="replace")

    def get_json(self, url: str):
        try:
            return json.loads(self.get(url))
        except json.JSONDecodeError as e:
            self.log[-1].update(ok=False, error="invalid JSON")
            raise FetchError("invalid JSON") from e
