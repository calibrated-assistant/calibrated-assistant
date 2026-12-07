"""Model routing by task (the owner's brief, item 7).

  * routine work and calibration mode -> the configured model (groq:openai/gpt-oss-120b, with its free-tier
    fallback chain). Nothing changes there.
  * think / inspire / reflect only -> an optional STRONGER model, when one is configured, under a daily cap.

Zero-spend rule: shipped with NO stronger model active. Turning one on is two settings:

  OTHMAN_STRONG_MODEL       e.g. groq:moonshotai/kimi-k2-instruct   (same spec format as config.toml [model])
  OTHMAN_STRONG_DAILY_TOKENS  daily cap in (estimated) tokens, default 200000; past it, the routine model answers

A provider that bills per token (anything that is not on FREE_PROVIDERS) is refused unless the owner also sets
OTHMAN_PAID_MODEL_APPROVED=1 and a money cap OTHMAN_STRONG_DAILY_USD (> 0) with OTHMAN_STRONG_USD_PER_MTOK.
Errors, timeouts and rate limits on the strong model fall back to the routine model for that call.
Token counts are estimated from text length (about 3.5 characters per token); the counter lives in the data
folder (routing_usage.json) and resets at midnight Asia/Jerusalem.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)

STRONG_KINDS = frozenset({"think", "deep", "inspire", "inspiration", "reflect"})
FREE_PROVIDERS = frozenset({"groq"})          # the key Othman already uses; free tier
DEFAULT_DAILY_TOKENS = 200_000
CHARS_PER_TOKEN = 3.5
_lock = threading.Lock()
_cache: dict[str, object] = {}


def _jerusalem_day(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        return now.astimezone(ZoneInfo("Asia/Jerusalem")).strftime("%Y-%m-%d")
    except Exception:                       # Windows without tzdata: fixed +2 is close enough for a daily counter
        return (now + timedelta(hours=2)).strftime("%Y-%m-%d")


def _num(env, name: str, default: float) -> float:
    try:
        return float(env.get(name, default))
    except (TypeError, ValueError):
        return default


class StrongPolicy:
    """Reads the settings once per call (env can change between restarts only, but tests pass their own env)."""

    def __init__(self, env=None, data_dir: Path | None = None, now=None):
        self.env = os.environ if env is None else env
        self.now = now
        if data_dir is None:
            from .paths import app_data_dir
            data_dir = app_data_dir(self.env)
        self.usage_path = Path(data_dir) / "routing_usage.json"

    @property
    def spec(self) -> str:
        return (self.env.get("OTHMAN_STRONG_MODEL") or "").strip()

    def refusal(self) -> str | None:
        """Why the strong model may not be used right now (None = allowed)."""
        if not self.spec:
            return "no stronger model configured"
        provider = self.spec.partition(":")[0].lower()
        if provider not in FREE_PROVIDERS:
            if self.env.get("OTHMAN_PAID_MODEL_APPROVED", "").strip() != "1":
                return f"provider {provider!r} may bill; needs the owner's approval (OTHMAN_PAID_MODEL_APPROVED=1)"
            if _num(self.env, "OTHMAN_STRONG_DAILY_USD", 0) <= 0 or _num(self.env, "OTHMAN_STRONG_USD_PER_MTOK", 0) <= 0:
                return "a paid model needs OTHMAN_STRONG_DAILY_USD and OTHMAN_STRONG_USD_PER_MTOK"
        used = self.used_today()
        if used >= self.daily_tokens():
            return f"daily cap reached ({int(used)} tokens)"
        return None

    def daily_tokens(self) -> float:
        cap = _num(self.env, "OTHMAN_STRONG_DAILY_TOKENS", DEFAULT_DAILY_TOKENS)
        per = _num(self.env, "OTHMAN_STRONG_USD_PER_MTOK", 0)
        usd = _num(self.env, "OTHMAN_STRONG_DAILY_USD", 0)
        if per > 0 and usd > 0:
            cap = min(cap, usd / per * 1_000_000)
        return cap

    def _read(self) -> dict:
        try:
            return json.loads(self.usage_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def used_today(self) -> float:
        d = self._read()
        return float(d.get("tokens", 0)) if d.get("day") == _jerusalem_day(self.now) else 0.0

    def add(self, tokens: float) -> None:
        with _lock:
            day = _jerusalem_day(self.now)
            d = self._read()
            if d.get("day") != day:
                d = {"day": day, "tokens": 0, "calls": 0}
            d["tokens"] = float(d.get("tokens", 0)) + max(0.0, tokens)
            d["calls"] = int(d.get("calls", 0)) + 1
            try:
                self.usage_path.parent.mkdir(parents=True, exist_ok=True)
                self.usage_path.write_text(json.dumps(d), encoding="utf-8")
            except OSError as e:
                log.warning("routing usage not saved (%s)", type(e).__name__)

    def status(self) -> dict:
        return {"strong_model": self.spec or None, "active": self.refusal() is None,
                "reason": self.refusal(), "used_today_tokens": int(self.used_today()),
                "daily_cap_tokens": int(self.daily_tokens())}


def _estimate(*texts) -> float:
    return sum(len(str(t or "")) for t in texts) / CHARS_PER_TOKEN


class StrongModel:
    """Tries the strong model; any failure (error, timeout, rate limit, cap) -> the routine model answers."""

    def __init__(self, strong, routine, policy: StrongPolicy):
        self._strong, self._routine, self.policy = strong, routine, policy

    def __getattr__(self, name):
        return getattr(self._routine, name)

    def _try(self, method: str, system, payload, **kw):
        if self.policy.refusal() is None:
            try:
                out = getattr(self._strong, method)(system, payload, **kw)
                self.policy.add(_estimate(system, json.dumps(payload, ensure_ascii=False) if not isinstance(payload, str)
                                          else payload, out))
                return out
            except TypeError:
                raise
            except Exception as e:
                log.warning("strong model failed (%s); the routine model answers", type(e).__name__)
        return getattr(self._routine, method)(system, payload, **kw)

    def complete_json(self, system: str, user: str, **kw) -> str:
        return self._try("complete_json", system, user, **kw)

    def converse(self, system: str, messages, **kw) -> str:
        return self._try("converse", system, messages, **kw)


def _build_strong(spec: str):
    with _lock:
        if spec not in _cache:
            from .models import build_model
            _cache[spec] = build_model(spec)
        return _cache[spec]


def for_task(model, kind: str, *, env=None, data_dir: Path | None = None, builder=None):
    """The model for a task kind. Routine kinds (and calibration) get `model` itself, untouched."""
    if model is None or (kind or "").lower() not in STRONG_KINDS:
        return model
    if getattr(model, "is_stub", False):
        return model
    policy = StrongPolicy(env, data_dir)
    why = policy.refusal()
    if why is not None:
        if policy.spec:
            log.info("strong model not used: %s", why)
        return model
    try:
        strong = (builder or _build_strong)(policy.spec)
    except Exception as e:
        log.warning("strong model %s unavailable (%s); routine model answers", policy.spec, type(e).__name__)
        return model
    return StrongModel(strong, model, policy)
