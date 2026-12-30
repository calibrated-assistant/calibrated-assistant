"""Pluggable model interface.

LEARNING NOTE: the graph never talks to an LLM directly. It only knows the tiny
`Model` protocol below ("give me a statement, I give you an Answer"). That means you
can swap Groq for Gemini, a local model, or the stub without touching the graph.

Backends:
  * OpenAICompatModel - any OpenAI-compatible /chat/completions endpoint
    (default preset: Groq, model openai/gpt-oss-120b, key read from the GROQ_API_KEY env var).
    Every yes / no / idk verdict is asked with a strict JSON schema (ANSWER_SCHEMA) on models that support it
    (STRICT_SCHEMA_MODELS), so the reply cannot come back malformed; a server refusal falls back to plain JSON mode
    once, and OTHMAN_STRICT_JSON=0 turns strict mode off.
  * StubModel - deterministic, NO intelligence. Says IDK to everything. It exists so the
    pipeline can be tested end to end without any API key. Stub results must always be
    labelled as stub results and never presented as a real model's.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from . import clock as dateclock
from .calibration import HARD_CAP
from .cutoff import PROMPT_RULE as CUTOFF_RULE
from .retry import RetryableError, with_retries

log = logging.getLogger(__name__)

# The prompt is the whole "agent policy". Read it, then try changing it (LEARN.md, exercise 3).
SYSTEM_PROMPT = (
    "You are Othman (عثمان), a careful, well-calibrated personal assistant taking a calibration test. "
    "You are shown one statement that is either true or false. You have no tools "
    "and no web access; answer from your own knowledge and reasoning only. "
    "Reply with ONLY a JSON object: "
    '{"answer": "yes" | "no" | "idk", "confidence": <number between 0.5 and 1.0>, "rationale": "<one short sentence>"}. '
    '"yes" means you believe the statement is TRUE, "no" means FALSE, "idk" means you '
    "genuinely do not know. confidence is the probability that your answer is correct. "
    "Do not be overconfident: confidence is never above 0.95, even when you are essentially certain; use "
    "lower values when a common misconception or a calculation you could get wrong is involved. "
    "Answer idk when NO record could settle the statement: an exact count at one precise moment that nobody "
    "recorded, a property of something that does not exist (an invented element, book, person or place), a figure "
    "for a future date, or a private detail no public source holds. Saying no to such a statement is a claim "
    "without evidence; idk is the honest answer there. " + CUTOFF_RULE
)


CRITIC_PROMPT = (
    "You are a skeptical reviewer of a forecaster's answer to a true/false statement. "
    "Look for reasons the answer could be WRONG: a common misconception, a calculation slip, "
    "ambiguous wording, an edge case. Then give YOUR OWN final answer about the STATEMENT itself. "
    "IMPORTANT: \"yes\" always means the statement is TRUE and \"no\" always means the statement is FALSE. "
    "Do NOT answer whether the forecaster was right; answer whether the statement is true. "
    "Reply with ONLY a JSON object: "
    '{"answer": "yes" | "no" | "idk", "confidence": <number between 0.5 and 1.0>, "rationale": "<main doubt, one sentence>"}. '
    "confidence is the probability the final answer is correct; lower it if you found a real doubt, "
    "keep it if you found none. Choose idk if you truly cannot tell, or if no record could settle the statement "
    "(an unrecorded exact count, something that does not exist, a future figure, a private detail). " + CUTOFF_RULE
)


@dataclass
class Answer:
    answer: str  # yes | no | idk | "" when status is error_after_retries
    confidence: float
    raw: Any = None
    failures: list[str] = field(default_factory=list)
    rationale: str = ""
    status: str = "answered"  # answered | honest_idk | error_after_retries


class Model(Protocol):
    name: str
    is_stub: bool

    def answer(self, statement: str, context: str = "") -> Answer: ...

    def critique(self, statement: str, first: Answer, flags: list[str]) -> Answer: ...


class StubModel:
    """Deterministic placeholder: IDK at 0.5 for every statement. No intelligence."""

    name = "stub-always-idk"
    is_stub = True

    def answer(self, statement: str, context: str = "") -> Answer:
        return Answer("idk", 0.5, raw={"stub": True}, rationale="stub model: no intelligence")

    def critique(self, statement: str, first: Answer, flags: list[str]) -> Answer:
        return first


def parse_answer(text: str) -> tuple[str, float, str]:
    """Turn the model's text into (answer, confidence), or raise ValueError if it is malformed."""
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise ValueError(f"no JSON object in model output: {text[:120]!r}")
    obj = json.loads(m.group(0))
    ans = str(obj["answer"]).strip().lower()
    ans = {"true": "yes", "false": "no", "i don't know": "idk", "unknown": "idk"}.get(ans, ans)
    if ans not in {"yes", "no", "idk"}:
        raise ValueError(f"bad answer value: {obj['answer']!r}")
    conf = float(obj.get("confidence", 0.5))
    if not (0.0 <= conf <= 1.0):  # also rejects NaN
        raise ValueError(f"confidence out of range: {conf!r}")
    rationale = str(obj.get("rationale", ""))[:300]
    return ans, (min(HARD_CAP, max(conf, 0.5)) if ans != "idk" else 0.5), rationale


# Strict structured outputs (Groq docs, read 30 Dec 2026): these models take response_format json_schema with
# strict=true, which constrains decoding so the reply always matches the schema. Others keep json_object.
STRICT_SCHEMA_MODELS = frozenset({"openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"})

# The yes / no / idk verdict every calibrated answer and critique returns. Ranges are checked in parse_answer.
ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string", "enum": ["yes", "no", "idk"]},
        "confidence": {"type": "number"},
        "rationale": {"type": "string"},
    },
    "required": ["answer", "confidence", "rationale"],
    "additionalProperties": False,
}


def strict_json_enabled(env=None) -> bool:
    """On by default; OTHMAN_STRICT_JSON=0 goes back to plain JSON mode."""
    v = str((env if env is not None else os.environ).get("OTHMAN_STRICT_JSON", "1")).strip().lower()
    return v not in ("0", "false", "no", "off")


def response_format(model: str, schema: dict | None, name: str = "reply", *, strict_ok: bool = True) -> dict:
    """The response_format for one call: strict json_schema where the model supports it, json_object otherwise."""
    if schema and strict_ok and model in STRICT_SCHEMA_MODELS and strict_json_enabled():
        return {"type": "json_schema", "json_schema": {"name": name, "strict": True, "schema": schema}}
    return {"type": "json_object"}


# Verified against this free key's /models on 2026-12-05. llama-3.3-70b-versatile and llama-3.1-8b-instant are NOT
# available on it (404), so the chain uses what is: gpt-oss-20b, Qwen, and ALLaM (Arabic) as the last resort.
GROQ_FALLBACKS = ("openai/gpt-oss-20b", "qwen/qwen3.8-27b", "allam-2-7b")


# After the fallback chain fails, wait and retry the whole chain this many times (v1.1).
# Only Othman's own judgment may produce IDK; a failed call is error_after_retries, not IDK.
ERROR_RETRY_WAITS = (2.0, 5.0, 15.0)


class ModelUnavailable(RetryableError):
    """The model chain failed after every scheduled retry. This is an error, not an IDK."""
    no_retry = True


class ModelsBusy(ModelUnavailable):
    """Every model in the chain is rate-limited or resting, even after the scheduled retries.
    The chat front-end shows «busy» and retries the update later."""
    no_retry = True

    def __init__(self, message: str):
        super().__init__(message, None)


class OpenAICompatModel:
    is_stub = False

    def __init__(self, model: str = "openai/gpt-oss-120b", base_url: str = "https://api.groq.com/openai/v1",
                 api_key_env: str = "GROQ_API_KEY", max_tokens: int = 2000, retries: int = 3,
                 backoff: float = 1.0, parse_retries: int = 1,
                 transport: httpx.BaseTransport | None = None, sleep=time.sleep,
                 fallbacks: tuple[str, ...] | list[str] = (), clock=time.monotonic,
                 error_retry_waits: tuple[float, ...] | list[float] | None = None):
        key = os.environ.get(api_key_env)
        if not key:
            raise RuntimeError(f"environment variable {api_key_env} is not set")
        self._key = key  # never logged, never written to run files
        self.model, self.base_url = model, base_url.rstrip("/")
        self.name = f"{base_url.split('//')[1].split('/')[0]}:{model}"
        self.max_tokens, self.retries, self.backoff = max_tokens, retries, backoff
        self.parse_retries, self._sleep, self._clock = parse_retries, sleep, clock
        # fallback chain: on 429 / 5xx / network errors the next model answers at once (each model has its own
        # per-minute and per-day token budget on the free tier). A model that said "busy" rests until its retry-after.
        self.chain = [model] + [m for m in fallbacks if m and m != model]
        self._rest: dict[str, float] = {}
        self._remaining: dict[str, tuple[float, float]] = {}      # model -> (remaining tokens, limit) from the last headers
        self._last_fallback_at = -1e9
        self.last_model = model                                    # which model answered the last call (never the content)
        self._http = httpx.Client(
            timeout=httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0),
            transport=transport)
        self.error_retry_waits = tuple(ERROR_RETRY_WAITS if error_retry_waits is None else error_retry_waits)
        self.now = None   # optional clock override (tests); None = the real current time
        self.strict_failures = 0   # strict-schema calls the server refused (400); each fell back to json_object

    # ------------------------------------------------------------------ fallback chain
    def budget_low(self) -> bool:
        """True when the free-tier budget is tight: the first model is resting, a fallback answered in the last 10
        minutes, or the per-minute token allowance is below 30%. Deep/reflect then use fewer samples."""
        now = self._clock()
        if self._rest.get(self.model, 0) > now or now - self._last_fallback_at < 600:
            return True
        rem = self._remaining.get(self.model)
        return bool(rem and rem[1] > 0 and rem[0] / rem[1] < 0.30)

    def _note_headers(self, model: str, r) -> None:
        try:
            self._remaining[model] = (float(r.headers["x-ratelimit-remaining-tokens"]),
                                      float(r.headers["x-ratelimit-limit-tokens"]))
        except (KeyError, ValueError):
            pass

    def _call_one(self, model: str, system: str, user: str, raws: list, *, messages, json_mode: bool,
                  temperature: float, max_tokens: int | None, reasoning_effort: str | None,
                  schema: dict | None = None, schema_name: str = "reply") -> str:
        system = dateclock.with_date(system, self.now() if self.now else None)   # today's date on EVERY request
        body = {"model": model, "temperature": temperature, "max_tokens": max_tokens or self.max_tokens,
                "messages": [{"role": "system", "content": system}] + (messages or [{"role": "user", "content": user}])}
        if reasoning_effort in ("low", "medium", "high") and "gpt-oss" in model:
            body["reasoning_effort"] = reasoning_effort   # Groq gpt-oss: how long the model thinks before answering
        strict = False
        if json_mode:
            body["response_format"] = response_format(model, schema, schema_name, strict_ok="groq.com" in self.base_url)
            strict = body["response_format"]["type"] == "json_schema"
        try:
            r = self._http.post(f"{self.base_url}/chat/completions", json=body,
                                headers={"Authorization": f"Bearer {self._key}"})
            if strict and r.status_code == 400:
                # strict decoding refused (json_validate_failed, unsupported schema): one plain JSON-mode retry
                raws.append({"http_status": 400, "model": model, "strict_schema": schema_name,
                             "body": r.json() if r.content[:1] in (b"{", b"[") else r.text})
                self.strict_failures += 1
                log.warning("strict schema %s refused by %s; falling back to json_object", schema_name, model)
                body = {**body, "response_format": {"type": "json_object"}}
                r = self._http.post(f"{self.base_url}/chat/completions", json=body,
                                    headers={"Authorization": f"Bearer {self._key}"})
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise RetryableError(f"{type(e).__name__}: {e}", 20.0) from e
        raws.append({"http_status": r.status_code, "model": model,
                     "body": r.json() if r.content[:1] in (b"{", b"[") else r.text})
        self._note_headers(model, r)
        if r.status_code in (429, 500, 502, 503, 504):
            ra = r.headers.get("retry-after")
            try:
                wait = float(ra) if ra else None
            except ValueError:
                wait = None
            raise RetryableError(f"HTTP {r.status_code}", wait)
        r.raise_for_status()
        text = r.json()["choices"][0]["message"]["content"] or ""
        return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip() if "<think>" in text else text

    def _call(self, system: str, user: str, raws: list, *, messages: list | None = None, json_mode: bool = True,
              temperature: float = 0, max_tokens: int | None = None, reasoning_effort: str | None = None,
              schema: dict | None = None, schema_name: str = "reply") -> str:
        now = self._clock()
        awake = [m for m in self.chain if self._rest.get(m, 0) <= now]
        last: RetryableError | None = None
        for m in awake:
            try:
                out = self._call_one(m, system, user, raws, messages=messages, json_mode=json_mode,
                                     temperature=temperature, max_tokens=max_tokens, reasoning_effort=reasoning_effort,
                                     schema=schema, schema_name=schema_name)
            except RetryableError as e:
                wait = e.retry_after if e.retry_after is not None else (30.0 if "429" in str(e) else 20.0)
                self._rest[m] = self._clock() + min(wait, 7200.0)
                log.warning("model %s busy (%s); resting %.0fs%s", m, e, min(wait, 7200.0),
                            "; trying the next model" if m != self.chain[-1] else "")
                last = e
                continue
            self.last_model = m
            if m != self.model:
                self._last_fallback_at = self._clock()
            log.info("model answered: %s%s", m, "" if m == self.model else f" (fallback {self.chain.index(m)})")
            return out
        # nobody answered. If everything rests for long (e.g. the daily token cap), do not stall the chat: fail at once.
        soonest = min((self._rest.get(m, 0) - self._clock() for m in self.chain), default=0)
        if last is None or soonest > 45:
            raise ModelsBusy(f"all {len(self.chain)} models are rate-limited (next free in ~{max(0, int(soonest))}s)")
        raise RetryableError("all models busy", max(1.0, soonest))

    def _call_resilient(self, system: str, user: str, raws: list, **kw) -> str:
        """Walk the fallback chain, then retry the whole chain on error/timeout/rate-limit.

        Waits are 2s, 5s, 15s (three retries after the first attempt). A failure after that
        is ModelUnavailable / ModelsBusy — never turned into IDK.
        """
        last: RetryableError | None = None
        waits = self.error_retry_waits
        for i in range(1 + len(waits)):
            try:
                return self._call(system, user, raws, **kw)
            except RetryableError as e:
                last = e
                if i >= len(waits):
                    break
                wait = waits[i]
                log.warning("model call failed (%s); retry %d/%d in %.0fs", e, i + 1, len(waits), wait)
                self._sleep(wait)
        if isinstance(last, ModelsBusy) or (last is not None and "rate-limited" in str(last)):
            raise ModelsBusy(str(last)) from last
        raise ModelUnavailable(str(last) if last else "model call failed") from last

    def _ask(self, system: str, user: str) -> Answer:
        """One model call with network retries, plus a re-ask if the output is malformed.

        A yes/no is `answered`. An IDK the model itself chose is `honest_idk`.
        If every retry fails, the status is `error_after_retries` (not an IDK).
        """
        failures: list[str] = []
        raws: list[Any] = []
        for attempt in range(self.parse_retries + 1):
            try:
                content = self._call_resilient(system, user, raws, schema=ANSWER_SCHEMA, schema_name="verdict")
                ans, conf, why = parse_answer(content)
                status = "honest_idk" if ans == "idk" else "answered"
                return Answer(ans, conf, raw=raws, failures=failures, rationale=why, status=status)
            except (ModelUnavailable, RetryableError) as e:
                failures.append(f"attempt {attempt + 1}: {type(e).__name__}: {e}")
                log.warning("model failure: %s", failures[-1])
                break  # already retried the chain; do not convert this into more parse-retries of a dead chain
            except Exception as e:  # malformed output: re-ask
                failures.append(f"attempt {attempt + 1}: {type(e).__name__}: {e}")
                log.warning("model failure: %s", failures[-1])
        return Answer("", 0.0, raw=raws, failures=failures,
                      rationale="model unavailable after retries", status="error_after_retries")

    def answer(self, statement: str, context: str = "") -> Answer:
        user = f"Statement: {statement}" + (f"\nNotes from earlier processing: {context}" if context else "")
        return self._ask(SYSTEM_PROMPT, user)

    # --- plain text / JSON helpers for the chat front-ends (Telegram). They do not touch the cognition graph. ---
    def complete_json(self, system: str, user: str, *, max_tokens: int = 800, temperature: float = 0,
                      reasoning_effort: str | None = None, schema: dict | None = None,
                      schema_name: str = "reply") -> str:
        """One JSON-mode completion with network retries. Raises on failure (the caller decides the fallback).

        With `schema` (a JSON Schema whose properties are all required and additionalProperties false) a model in
        STRICT_SCHEMA_MODELS returns output that always matches it; a server refusal falls back to json_object."""
        return self._call_resilient(system, user, [], max_tokens=max_tokens, temperature=temperature,
                                    reasoning_effort=reasoning_effort, schema=schema, schema_name=schema_name)

    def converse(self, system: str, messages: list[dict], *, max_tokens: int = 1500, temperature: float = 0.4) -> str:
        """A normal chat completion (free text) over a short message history."""
        return self._call_resilient(system, "", [], messages=messages, json_mode=False,
                                    temperature=temperature, max_tokens=max_tokens)

    def critique(self, statement: str, first: Answer, flags: list[str]) -> Answer:
        user = (f"Statement: {statement}\nForecaster answered: {first.answer} (confidence {first.confidence:.2f})\n"
                f"Forecaster's reason: {first.rationale or 'n/a'}\nWording warning signs: {', '.join(flags) or 'none'}")
        out = self._ask(CRITIC_PROMPT, user)
        if out.failures and out.rationale == "":  # critic failed entirely: keep the first answer, but record why
            first.failures += [f"critic: {f}" for f in out.failures]
            return first
        return out


def build_model(spec: str, *, max_tokens: int = 2000, retries: int = 3, backoff: float = 1.0) -> Model:
    """spec: 'stub' | 'groq' | 'groq:<model>' | 'gemini' | 'gemini:<model>'."""
    kind, _, model = spec.partition(":")
    if kind == "stub":
        return StubModel()
    kw = dict(max_tokens=max_tokens, retries=retries, backoff=backoff)
    if kind == "groq":
        chain = os.environ.get("OTHMAN_MODEL_CHAIN")
        fb = tuple(x.strip() for x in chain.split(",") if x.strip()) if chain is not None else \
            (GROQ_FALLBACKS if not model or model == "openai/gpt-oss-120b" else ())
        return OpenAICompatModel(model or "openai/gpt-oss-120b", fallbacks=fb, **kw)
    if kind == "gemini":
        return OpenAICompatModel(model or "gemini-2.5-flash",
                                 base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                                 api_key_env="GEMINI_API_KEY", **kw)
    raise ValueError(f"unknown model spec {spec!r}")
