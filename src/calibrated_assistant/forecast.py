"""MODULE 4d - FORECASTER: turn fresh public data into P(yes) for a pool question.

Pool questions look like "Will <public source> show at least K at <future time>?". The rule that
decides them is public, and so is the data the rule reads. This module does what any careful
person would do before betting: look at the *current* public data, estimate how it could move
until the deadline, and say how likely "at least K" is.

It is deliberately simple, transparent statistics - not a trading model:

  * prices / FX rates   -> log-normal random walk, zero drift, volatility from recent returns
                           (inflated a little: real markets have fat tails)
  * weather             -> the public forecast for that day, with a forecast-error spread that grows with lead time
  * daily counts/volumes -> what the same quantity did on the same weekday in recent weeks
                           (Student-t, because 4-5 samples are very few) or on recent days (empirical rate)
  * Bitcoin blocks      -> Poisson with the current average block time

The output is only a PROBABILITY. The brain still applies its own rules afterwards (risk cap, memory
shrink, and the IDK threshold), so a weak or noisy estimate ends up as "I don't know".
If a source is unsupported, stale, or a fetch fails, this module raises and the answer is IDK.

Adapters only build URLs from validated parameters and only call hosts on the allowlist in `webtool`.
"""
from __future__ import annotations

import csv
import io
import math
import re
import statistics
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable
from urllib.parse import parse_qs, quote, unquote, urlsplit
from zoneinfo import ZoneInfo

from .webtool import FetchError, PublicFetcher

VOL_INFLATION = 1.25        # multiply price volatility: fat tails and vol clustering
FX_INFLATION = 1.15
WEATHER_BASE_SD = 2.0       # deg C forecast error at 0-1 days lead
WEATHER_SD_PER_DAY = 0.4    # extra spread per additional day of lead
WEATHER_SOURCE_GAP_SD = 0.5  # forecast model vs the archive that resolves the question
USGS_WINDOW_DAYS = 45
SAME_WEEKDAY_SAMPLES = 5


class Unsupported(RuntimeError):
    """We cannot (or should not) form an estimate for this question. The answer is IDK."""


@dataclass
class Estimate:
    p_yes: float
    summary: str
    model: str
    details: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


# ------------------------------------------------------------------ small statistics toolbox

def phi(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _betacf(a: float, b: float, x: float) -> float:
    tiny, qab, qap, qam = 1e-30, a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 300):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 3e-12:
            break
    return h


def _betainc(a: float, b: float, x: float) -> float:
    """Regularised incomplete beta function I_x(a, b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ln_bt = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1.0 - x)
    if x < (a + 1.0) / (a + b + 2.0):
        return math.exp(ln_bt) * _betacf(a, b, x) / a
    return 1.0 - math.exp(ln_bt) * _betacf(b, a, 1.0 - x) / b


def t_cdf(t: float, df: float) -> float:
    """CDF of Student's t distribution."""
    x = df / (df + t * t)
    tail = 0.5 * _betainc(df / 2.0, 0.5, x)
    return 1.0 - tail if t > 0 else tail


class LogNormal:
    """Price at a future time: ln S_T ~ N(ln S - sigma^2/2, sigma^2) (zero expected drift)."""
    discrete = False

    def __init__(self, spot: float, sigma_t: float):
        self.spot, self.sigma = spot, max(sigma_t, 1e-9)

    def p_ge(self, k: float) -> float:
        if k <= 0:
            return 1.0
        mu = math.log(self.spot) - 0.5 * self.sigma ** 2
        return 1.0 - phi((math.log(k) - mu) / self.sigma)


class Normal:
    def __init__(self, mean: float, sd: float, discrete: bool = False):
        self.mean, self.sd, self.discrete = mean, max(sd, 1e-9), discrete

    def p_ge(self, k: float) -> float:
        edge = k - 0.5 if self.discrete else k
        return 1.0 - phi((edge - self.mean) / self.sd)


class StudentT:
    """Predictive distribution for the next sample, from n past samples (df = n - 1)."""

    def __init__(self, mean: float, scale: float, df: float, discrete: bool = False):
        self.mean, self.scale, self.df, self.discrete = mean, max(scale, 1e-9), df, discrete

    def p_ge(self, k: float) -> float:
        edge = k - 0.5 if self.discrete else k
        return 1.0 - t_cdf((edge - self.mean) / self.scale, self.df)


class Empirical:
    """Share of past periods that reached k, with Laplace smoothing so it is never exactly 0 or 1."""
    discrete = True

    def __init__(self, samples: list[float]):
        self.samples = list(samples)

    def p_ge(self, k: float) -> float:
        hits = sum(1 for x in self.samples if x >= k)
        return (hits + 1) / (len(self.samples) + 2)


class Poisson:
    discrete = True

    def __init__(self, lam: float):
        self.lam = max(lam, 1e-9)

    def p_ge(self, k: float) -> float:
        n = math.ceil(k)
        if n <= 0:
            return 1.0
        below = 0.0
        for i in range(n):
            below += math.exp(-self.lam + i * math.log(self.lam) - math.lgamma(i + 1))
        return max(0.0, min(1.0, 1.0 - below))


_COMPARE = re.compile(
    r"\b(at least|no less than|at most|no more than|more than|greater than|above|over|exceeds?|"
    r"less than|fewer than|below|under)\s+(?:about\s+)?\$?(-?\d[\d,]*(?:\.\d+)?)", re.I)
_OPS = {"at least": "ge", "no less than": "ge", "at most": "le", "no more than": "le", "more than": "gt",
        "greater than": "gt", "above": "gt", "over": "gt", "exceed": "gt", "exceeds": "gt",
        "less than": "lt", "fewer than": "lt", "below": "lt", "under": "lt"}


def parse_comparison(statement: str) -> tuple[str, float]:
    """('ge', 44.0) for '... be at least 44 ...'. Raises Unsupported if the wording is not understood."""
    m = _COMPARE.search(statement)
    if not m:
        raise Unsupported("could not find the threshold in the question")
    return _OPS[m.group(1).lower()], float(m.group(2).replace(",", ""))


def p_yes_from(dist, op: str, k: float) -> float:
    whole = float(k).is_integer()
    if op == "ge":
        p = dist.p_ge(k)
    elif op == "gt":
        p = dist.p_ge(k + 1 if (dist.discrete and whole) else k)
    elif op == "lt":
        p = 1.0 - dist.p_ge(k)
    elif op == "le":
        p = 1.0 - dist.p_ge(k + 1 if (dist.discrete and whole) else k)
    else:  # pragma: no cover
        raise Unsupported(f"unknown comparison {op}")
    return min(1.0, max(0.0, p))


def sample_predictive(samples: list[float], *, discrete: bool, rel_floor: float = 0.0) -> StudentT:
    n = len(samples)
    if n < 3:
        raise Unsupported(f"only {n} comparable past samples (need 3)")
    mean = statistics.fmean(samples)
    sd = statistics.stdev(samples)
    floor = max(math.sqrt(max(mean, 0.0)) if discrete else 0.0, mean * rel_floor, 1e-9)
    return StudentT(mean, max(sd, floor) * math.sqrt(1.0 + 1.0 / n), n - 1, discrete)


# ------------------------------------------------------------------ shared parsing helpers

@dataclass
class Question:
    text: str
    url: str
    rule: str = ""


_WHEN = re.compile(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})\s*(GMT\+2|GMT\+02:00|GMT|UTC)?")


def _tzinfo(label: str | None) -> timezone:
    if label and label.upper().startswith("GMT+2"):
        return timezone(timedelta(hours=2))
    return timezone.utc


def parse_when(text: str, which: int = 0) -> datetime:
    ms = list(_WHEN.finditer(text))
    if len(ms) <= which:
        raise Unsupported("could not find the target time in the question")
    m = ms[which]
    label = m.group(3) or next((x.group(3) for x in ms[which + 1:] if x.group(3)), None)  # "09:00 and 21:00 GMT+2": one zone for both
    d = datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M")
    return d.replace(tzinfo=_tzinfo(label))


def _qs(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def _iso_utc(s: str) -> datetime:
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError as e:
        raise Unsupported(f"bad time in the question's source URL: {s!r}") from e
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _utc_day(d: datetime | date) -> date:
    return d.astimezone(timezone.utc).date() if isinstance(d, datetime) else d


def _require_day_window(start: datetime, end: datetime) -> None:
    if end - start != timedelta(days=1):
        raise Unsupported("only one-day windows are supported")


def _same_weekday_dates(target: date, last_available: date, count: int) -> list[date]:
    d = target - timedelta(days=7)
    while d > last_available:
        d -= timedelta(days=7)
    out: list[date] = []
    while len(out) < count:
        out.append(d)
        d -= timedelta(days=7)
    return out


def _stdev_returns(rets: list[float]) -> float:
    if len(rets) < 20:
        raise Unsupported("not enough price history to measure volatility")
    return statistics.stdev(rets)


# ------------------------------------------------------------------ adapters

def _coingecko(q: Question, fx: PublicFetcher, now: datetime) -> Estimate:
    path, qs = urlsplit(q.url).path, _qs(q.url)
    m = re.search(r"/coins/([a-z0-9-]{1,64})/", path)
    coin = m.group(1) if m else qs.get("ids", "")
    vs = (qs.get("vs_currency") or qs.get("vs_currencies") or "usd").lower()
    if not re.fullmatch(r"[a-z0-9-]{1,64}", coin) or not re.fullmatch(r"[a-z]{2,10}", vs):
        raise Unsupported("unrecognised CoinGecko coin or currency")
    op, k = parse_comparison(q.text)
    target = parse_when(q.text)
    hours = (target - now).total_seconds() / 3600
    if hours <= 0:
        raise Unsupported("the target time has already passed")
    data = fx.get_json(f"https://api.coingecko.com/api/v3/coins/{coin}/market_chart?vs_currency={vs}&days=14")
    pts = [(float(t), float(p)) for t, p in (data.get("prices") or []) if p and p > 0]
    if len(pts) < 100:
        raise Unsupported("too little CoinGecko price history")
    last_ts, spot = pts[-1]
    if now.timestamp() * 1000 - last_ts > 3 * 3600 * 1000:
        raise Unsupported("CoinGecko price is stale")
    rets = []
    for (t0, p0), (t1, p1) in zip(pts, pts[1:]):
        dt_h = (t1 - t0) / 3.6e6
        if 0 < dt_h <= 6:
            rets.append(math.log(p1 / p0) / math.sqrt(dt_h))
    sig_h = _stdev_returns(rets)
    sig_t = sig_h * math.sqrt(hours) * VOL_INFLATION
    p = p_yes_from(LogNormal(spot, sig_t), op, k)
    return Estimate(p, f"CoinGecko {coin}/{vs}: spot {spot:g}, hourly volatility {sig_h * 100:.2f}%, {hours:.1f}h to the deadline, "
                       f"threshold {k:g} -> P(yes)={p:.3f}", "lognormal-random-walk",
                    {"spot": spot, "sigma_hourly": sig_h, "hours": hours, "threshold": k, "op": op})


def _open_meteo(q: Question, fx: PublicFetcher, now: datetime) -> Estimate:
    qs = _qs(q.url)
    try:
        lat, lon = float(qs["latitude"]), float(qs["longitude"])
        day = date.fromisoformat(qs["start_date"])
    except (KeyError, ValueError) as e:
        raise Unsupported("Open-Meteo question has no usable location/date") from e
    tz = qs.get("timezone", "UTC")
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or not re.fullmatch(r"[A-Za-z0-9_+\-/]{1,40}", tz):
        raise Unsupported("Open-Meteo parameters out of range")
    try:
        today = now.astimezone(ZoneInfo(tz)).date()
    except Exception as e:
        raise Unsupported("unknown time zone") from e
    lead = (day - today).days
    if lead < 0 or lead > 14:
        raise Unsupported(f"forecast lead of {lead} days is outside 0-14")
    op, k = parse_comparison(q.text)
    data = fx.get_json("https://api.open-meteo.com/v1/forecast?"
                       f"latitude={lat}&longitude={lon}&daily=temperature_2m_max&timezone={quote(tz, safe='/')}"
                       f"&start_date={day}&end_date={day}")
    daily = data.get("daily") or {}
    if (daily.get("time") or [None])[0] != str(day):
        raise Unsupported("forecast response is for a different day")
    val = (daily.get("temperature_2m_max") or [None])[0]
    if not isinstance(val, (int, float)):
        raise Unsupported("forecast has no value for that day")
    sd = math.hypot(WEATHER_BASE_SD + WEATHER_SD_PER_DAY * max(0, lead - 1), WEATHER_SOURCE_GAP_SD)
    p = p_yes_from(Normal(float(val), sd), op, k)
    return Estimate(p, f"Open-Meteo forecast max {val:g} C for {day} ({lead}d ahead), error spread {sd:.1f} C, threshold {k:g} -> P(yes)={p:.3f}",
                    "forecast-plus-error-spread", {"forecast": val, "sd": sd, "lead_days": lead, "threshold": k, "op": op})


def _usgs(q: Question, fx: PublicFetcher, now: datetime) -> Estimate:
    qs = _qs(q.url)
    try:
        start, end = _iso_utc(qs["starttime"]), _iso_utc(qs["endtime"])
        minmag = float(qs["minmagnitude"])
    except (KeyError, ValueError) as e:
        raise Unsupported("USGS question has no usable window/magnitude") from e
    _require_day_window(start, end)
    if not 4.0 <= minmag <= 9.0:
        raise Unsupported("minimum magnitude outside 4.0-9.0")
    if start <= now:
        raise Unsupported("the counting window has already started")
    op, k = parse_comparison(q.text)
    stop = datetime.combine(now.astimezone(timezone.utc).date(), datetime.min.time(), tzinfo=timezone.utc)
    begin = stop - timedelta(days=USGS_WINDOW_DAYS)
    text = fx.get_text("https://earthquake.usgs.gov/fdsnws/event/1/query?format=csv"
                       f"&starttime={begin:%Y-%m-%dT%H:%M:%S}&endtime={stop:%Y-%m-%dT%H:%M:%S}"
                       f"&minmagnitude={minmag}&orderby=time&limit=20000")
    rows = list(csv.DictReader(io.StringIO(text)))
    if rows and "time" not in rows[0]:
        raise Unsupported("unexpected USGS response")
    if len(rows) >= 20000:
        raise Unsupported("USGS response was truncated")
    counts = {begin.date() + timedelta(days=i): 0 for i in range(USGS_WINDOW_DAYS)}
    for r in rows:
        try:
            if float(r.get("mag") or 0) < minmag:
                continue
            d = date.fromisoformat(r["time"][:10])
        except (ValueError, KeyError):
            continue
        if d in counts:
            counts[d] += 1
    daily = list(counts.values())
    p = p_yes_from(Empirical(daily), op, k)
    hits = sum(1 for x in daily if x >= k)
    return Estimate(p, f"USGS M{minmag:g}+ per day over the last {USGS_WINDOW_DAYS} complete days: mean {statistics.fmean(daily):.1f}, "
                       f"min {min(daily)}, max {max(daily)}; {hits}/{USGS_WINDOW_DAYS} days reached {k:g} -> P(yes)={p:.3f}",
                    "empirical-daily-rate", {"daily_counts": daily, "threshold": k, "op": op, "hits": hits})


def _github(q: Question, fx: PublicFetcher, now: datetime) -> Estimate:
    m = re.fullmatch(r"/repos/([A-Za-z0-9_.-]{1,100})/([A-Za-z0-9_.-]{1,100})/commits", urlsplit(q.url).path)
    qs = _qs(q.url)
    if not m or "since" not in qs or "until" not in qs:
        raise Unsupported("unrecognised GitHub commits URL")
    owner, repo = m.groups()
    start, end = _iso_utc(qs["since"]), _iso_utc(qs["until"])
    _require_day_window(start, end)
    if start <= now:
        raise Unsupported("the counting window has already started")
    op, k = parse_comparison(q.text)
    samples: list[int] = []
    truncated = False
    for j in range(1, 5):
        s, e = start - timedelta(days=7 * j), end - timedelta(days=7 * j)
        n, page = 0, 1
        while page <= 3:
            items = fx.get_json(f"https://api.github.com/repos/{owner}/{repo}/commits?since={s:%Y-%m-%dT%H:%M:%SZ}"
                                f"&until={e:%Y-%m-%dT%H:%M:%SZ}&per_page=100&page={page}")
            if not isinstance(items, list):
                raise Unsupported("unexpected GitHub response")
            for it in items:
                try:
                    cd = _iso_utc(it["commit"]["committer"]["date"])
                except (KeyError, TypeError, Unsupported):
                    continue
                if s <= cd < e:
                    n += 1
            if len(items) < 100:
                break
            page += 1
        else:
            truncated = True
        samples.append(n)
    dist = sample_predictive([float(x) for x in samples], discrete=True)
    p = p_yes_from(dist, op, k)
    return Estimate(p, f"GitHub {owner}/{repo}: commits on the same weekday in the last 4 weeks = {samples}"
                       f"{' (a page limit was hit)' if truncated else ''}; threshold {k:g} -> P(yes)={p:.3f}",
                    "same-weekday-student-t", {"samples": samples, "threshold": k, "op": op, "truncated": truncated})


def _daily_series_estimate(label: str, series: dict[date, float], target: date, q_text: str, rel_floor: float) -> Estimate:
    op, k = parse_comparison(q_text)
    last = max(series)
    wanted = _same_weekday_dates(target, last, SAME_WEEKDAY_SAMPLES)
    samples = [series[d] for d in wanted if series.get(d)]
    dist = sample_predictive(samples, discrete=False, rel_floor=rel_floor)
    p = p_yes_from(dist, op, k)
    return Estimate(p, f"{label}: the last {len(samples)} same-weekday values were {[int(x) for x in samples]}; threshold {k:g} -> P(yes)={p:.3f}",
                    "same-weekday-student-t", {"samples": samples, "threshold": k, "op": op, "target": str(target)})


def _npm(q: Question, fx: PublicFetcher, now: datetime) -> Estimate:
    m = re.fullmatch(r"/downloads/point/(\d{4}-\d{2}-\d{2}):(\d{4}-\d{2}-\d{2})/(.+)", urlsplit(q.url).path)
    if not m or m.group(1) != m.group(2):
        raise Unsupported("unrecognised npm downloads URL")
    pkg = unquote(m.group(3))
    if not re.fullmatch(r"(@[a-z0-9._-]+/)?[a-z0-9._-]+", pkg):
        raise Unsupported("unrecognised npm package name")
    target = date.fromisoformat(m.group(1))
    if target <= _utc_day(now):
        raise Unsupported("the counting day is not in the future")
    end = min(target - timedelta(days=1), _utc_day(now) - timedelta(days=2))
    start = end - timedelta(days=41)
    data = fx.get_json(f"https://api.npmjs.org/downloads/range/{start}:{end}/{quote(pkg, safe='@/')}")
    series = {date.fromisoformat(x["day"]): float(x["downloads"]) for x in data.get("downloads", []) if x.get("downloads")}
    if not series:
        raise Unsupported("npm returned no download history")
    return _daily_series_estimate(f"npm {pkg}", series, target, q.text, rel_floor=0.03)


def _wikipedia(q: Question, fx: PublicFetcher, now: datetime) -> Estimate:
    m = re.fullmatch(r"/api/rest_v1/metrics/pageviews/per-article/([a-z]{2,3}\.wikipedia)/(all-access|desktop|mobile-app|mobile-web)/"
                     r"(all-agents|user|spider|automated)/([A-Za-z0-9_%().,:'!~*-]{1,200})/daily/(\d{8})(?:\d\d)?/(\d{8})(?:\d\d)?",
                     urlsplit(q.url).path)
    if not m or m.group(5) != m.group(6):
        raise Unsupported("unrecognised Wikipedia pageviews URL")
    project, access, agent, article, d0, _ = m.groups()
    target = datetime.strptime(d0, "%Y%m%d").date()
    if target <= _utc_day(now):
        raise Unsupported("the counting day is not in the future")
    end = min(target - timedelta(days=1), _utc_day(now) - timedelta(days=1))
    start = end - timedelta(days=41)
    data = fx.get_json(f"https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/{project}/{access}/{agent}/{article}"
                       f"/daily/{start:%Y%m%d}/{end:%Y%m%d}")
    series = {datetime.strptime(x["timestamp"][:8], "%Y%m%d").date(): float(x["views"]) for x in data.get("items", []) if x.get("views")}
    if not series:
        raise Unsupported("Wikipedia returned no pageviews")
    return _daily_series_estimate(f"Wikipedia {project}:{unquote(article)}", series, target, q.text, rel_floor=0.05)


def _ecb(q: Question, fx: PublicFetcher, now: datetime) -> Estimate:
    m = re.search(r"reference rate for ([A-Z]{3}) on (\d{4}-\d{2}-\d{2})", q.text)
    if not m:
        raise Unsupported("could not find the currency/date in the ECB question")
    cur, target = m.group(1), date.fromisoformat(m.group(2))
    if target.weekday() >= 5:
        raise Unsupported("the ECB publishes no rate on weekends")
    op, k = parse_comparison(q.text)
    raw = fx.get("https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml")
    if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
        raise Unsupported("unexpected XML declarations in the ECB feed")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as e:
        raise Unsupported("unparseable ECB feed") from e
    obs: dict[date, float] = {}
    for node in root.iter():
        if node.tag.endswith("}Cube") and "time" in node.attrib:
            d = date.fromisoformat(node.attrib["time"])
            for c in node:
                if c.attrib.get("currency") == cur:
                    obs[d] = float(c.attrib["rate"])
    days = sorted(obs)
    if len(days) < 40:
        raise Unsupported(f"too little ECB history for {cur}")
    last = days[-1]
    if target <= last:
        raise Unsupported("the ECB rate for that day is already published")
    tail = days[-61:]          # consecutive fixings (a bug paired the list with itself when fewer than 61 existed)
    rets = [math.log(obs[b] / obs[a]) for a, b in zip(tail, tail[1:])]
    sig_d = _stdev_returns(rets)
    bdays = sum(1 for i in range(1, (target - last).days + 1) if (last + timedelta(days=i)).weekday() < 5)
    sig_t = sig_d * math.sqrt(bdays) * FX_INFLATION
    spot = obs[last]
    p = p_yes_from(LogNormal(spot, sig_t), op, k)
    return Estimate(p, f"ECB EUR/{cur}: last fixing {spot:g} on {last}, daily volatility {sig_d * 100:.2f}%, {bdays} business day(s) ahead, "
                       f"threshold {k:g} -> P(yes)={p:.3f}", "lognormal-random-walk",
                    {"spot": spot, "last_fixing": str(last), "sigma_daily": sig_d, "business_days": bdays, "threshold": k, "op": op})


def _mempool(q: Question, fx: PublicFetcher, now: datetime) -> Estimate:
    start, end = parse_when(q.text, 0), parse_when(q.text, 1)
    hours = (end - start).total_seconds() / 3600
    if hours <= 0 or start <= now:
        raise Unsupported("the block-counting window is not in the future")
    op, k = parse_comparison(q.text)
    data = fx.get_json("https://mempool.space/api/v1/difficulty-adjustment")
    avg_ms = float(data["timeAvg"])
    avg_ms = min(700_000.0, max(540_000.0, avg_ms))
    lam = hours * 3.6e6 / avg_ms
    p = p_yes_from(Poisson(lam), op, k)
    return Estimate(p, f"Bitcoin blocks: average block time {avg_ms / 60000:.1f} min -> {lam:.1f} expected blocks in {hours:.0f}h; "
                       f"threshold {k:g} -> P(yes)={p:.3f}", "poisson-block-rate",
                    {"expected_blocks": lam, "avg_block_ms": avg_ms, "threshold": k, "op": op})


ADAPTERS: dict[str, Callable[[Question, PublicFetcher, datetime], Estimate]] = {
    "api.coingecko.com": _coingecko,
    "archive-api.open-meteo.com": _open_meteo,
    "api.open-meteo.com": _open_meteo,
    # Mizan's daily weather questions (since 2026-12-23) are resolved by the Historical Forecast API. The host only
    # names the source: _open_meteo reads latitude/longitude/date/timezone from the URL and fetches the live
    # forecast from api.open-meteo.com, so this host is never contacted and stays off the fetch allowlist.
    "historical-forecast-api.open-meteo.com": _open_meteo,
    "earthquake.usgs.gov": _usgs,
    "api.github.com": _github,
    "api.npmjs.org": _npm,
    "www.ecb.europa.eu": _ecb,
    "wikimedia.org": _wikipedia,
    "mempool.space": _mempool,
}


_LOWER = {"ge": True, "gt": True, "le": False, "lt": False}


def split_compound(text: str) -> tuple[str, list[str]] | None:
    """'... at least 10 ... and less than 20?' -> ('and', [text with only clause 1, text with only clause 2]).

    None for a single comparison. Raises Unsupported when 'and' and 'or' are mixed (ambiguous without brackets).
    """
    ms = list(_COMPARE.finditer(text))
    if len(ms) < 2:
        return None
    joins = []
    clause_mode = False
    for a, b in zip(ms, ms[1:]):
        found = list(re.finditer(r"\b(and|or)\b", text[a.end():b.start()], re.I))
        if not found:
            raise Unsupported("two thresholds in one question without a clear 'and' / 'or'")
        m = found[-1]
        joins.append((m.group(1).lower(), a.end() + m.start()))
        if re.match(r"\s*(will|is|does|do|would|has|have)\b", text[a.end() + m.end():b.start()], re.I):
            clause_mode = True                     # "... and will B be ...": a second sentence
    kinds = {j for j, _ in joins}
    if len(kinds) > 1:
        raise Unsupported("the question mixes 'and' with 'or'")
    if clause_mode:
        cuts = [pos for _, pos in joins]
        segs = [text[:cuts[0]]] + [text[c + len(w):(cuts[i + 1] if i + 1 < len(cuts) else len(text))]
                                    for i, (w, c) in enumerate(joins)]
        parts = []
        for sgm in segs:
            sgm = sgm.strip().rstrip("?,;. ").strip()
            parts.append(sgm[:1].upper() + sgm[1:] + "?")
        return kinds.pop(), parts
    parts = []
    for i, keep in enumerate(ms):
        cut = []                                   # spans to delete: every other clause and the word joining it
        for j, other in enumerate(ms):
            if j == i:
                continue
            if j > 0:
                cut.append((joins[j - 1][1], other.end()))      # " and <clause j>"
            else:
                cut.append((other.start(), other.end()))         # first clause (its join word goes with the next one)
                if i > 0:
                    cut.append((joins[0][1], ms[1].start()))
        out, pos = [], 0
        for a, b in sorted(cut):
            if a < pos:
                a = pos
            out.append(text[pos:a])
            pos = max(pos, b)
        out.append(text[pos:])
        parts.append(re.sub(r"\s{2,}", " ", "".join(out)).replace(" ?", "?").strip())
    return kinds.pop(), parts


def _combine(kind: str, conds: list[tuple[str, float, float]], same_quantity: bool) -> tuple[float, str]:
    """Probability of 'A and B' / 'A or B' from the parts. Never above min (and) / never below max (or)."""
    ps = [p for _, _, p in conds]
    if same_quantity:
        lowers = [(k, p) for op, k, p in conds if _LOWER[op]]
        uppers = [(k, p) for op, k, p in conds if not _LOWER[op]]
        if kind == "and":
            lo = min((p for _, p in lowers), default=1.0)      # the strictest lower bound
            up = min((p for _, p in uppers), default=1.0)      # the strictest upper bound
            if lowers and uppers:                               # an interval on ONE quantity: P(L) + P(U) - 1, floored at 0
                return max(0.0, lo + up - 1.0), "same quantity, interval"
            return min(lo, up), "same quantity, the stricter bound"
        lo = max((p for _, p in lowers), default=0.0)
        up = max((p for _, p in uppers), default=0.0)
        if lowers and uppers:
            return min(1.0, lo + up), "same quantity, union of two tails"
        return max(lo, up), "same quantity, the looser bound"
    if kind == "and":                                           # different quantities: independence, capped by min
        prod = 1.0
        for p in ps:
            prod *= p
        return min(prod, min(ps)), "independent parts (product)"
    none = 1.0
    for p in ps:
        none *= (1 - p)
    return max(1 - none, max(ps)), "independent parts (union)"


def estimate(text: str, resolution_url: str, fx: PublicFetcher, *, resolution_rule: str = "",
             now: datetime | None = None) -> Estimate:
    """Fetch current public data for one pool question and return P(yes). Raises Unsupported / FetchError.

    A compound question ('A and B', 'A or B') is split into its conditions; each is estimated on its own and the
    answer is YES only if all hold (and) / any holds (or). P(A and B) never exceeds the smallest part.
    """
    comp = split_compound(text)
    if comp is not None:
        kind, parts = comp
        subs = [_estimate_one(t, resolution_url, fx, resolution_rule=resolution_rule, now=now) for t in parts]
        conds = [(*parse_comparison(t), e.p_yes) for t, e in zip(parts, subs)]
        bare = {" ".join(sorted(re.sub(r"[?,.;]", " ", _COMPARE.sub(" ", t)).lower().split())) for t in parts}   # same words = same quantity
        p, how = _combine(kind, conds, same_quantity=len(bare) == 1)
        return Estimate(p, f"compound ({kind}, {how}): " + " | ".join(e.summary for e in subs) + f" -> P(yes)={p:.3f}",
                        "compound", {"kind": kind, "parts": parts, "part_p": [e.p_yes for e in subs], "how": how})
    return _estimate_one(text, resolution_url, fx, resolution_rule=resolution_rule, now=now)


def _estimate_one(text: str, resolution_url: str, fx: PublicFetcher, *, resolution_rule: str = "",
                  now: datetime | None = None) -> Estimate:
    now = now or datetime.now(timezone.utc)
    host = (urlsplit(resolution_url or "").hostname or "").lower()
    fn = ADAPTERS.get(host)
    if fn is None:
        raise Unsupported(f"no reader for the source host {host or '?'}")
    try:
        return fn(Question(text, resolution_url, resolution_rule), fx, now)
    except (KeyError, TypeError, ValueError, AttributeError, IndexError, ZeroDivisionError) as e:
        raise Unsupported(f"unexpected data shape ({type(e).__name__})") from e
