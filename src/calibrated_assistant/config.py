"""Configuration: a TOML file plus environment-variable overrides.

Order of precedence (highest first): command-line flags > environment > config.toml > defaults.
Secrets (API keys) are NEVER stored in the config file: only the *name* of the env var is.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, fields, replace

from .calibration import FLOOR, HARD_CAP
from pathlib import Path

DEFAULT_CONFIG_PATH = Path("config.toml")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    model: str = "groq:openai/gpt-oss-120b"   # stub | groq[:model] | gemini[:model]
    model_max_tokens: int = 2000
    model_retries: int = 3
    mcp_url: str = "https://qants.fyi/mcp"    # the public Mizan MCP server
    mcp_timeout: float = 30.0
    mcp_retries: int = 3
    backoff: float = 1.0
    clamp_lo: float = 0.05                    # probabilities are kept inside [lo, hi]; hi never above 0.95
    clamp_hi: float = 0.95
    out_dir: str = "runs"
    memory_path: str = "memory/memory.sqlite3"  # long-term memory (local SQLite file)
    use_memory: bool = True
    critique: bool = True          # metacognition: second, skeptical LLM look at each answer
    idk_threshold: float = 0.55    # final confidence below this -> say IDK
    risky_cap: float = 0.95        # cap for statements with warning signs (absolutes, superlatives); also a forecast ceiling
    cited_cap: float = 0.90        # cap when the answer is backed by a cited public source (incl. Wikipedia)
    memory_cap: float = 0.80       # cap when the answer is from the model's own memory, no source
    tool_verified_cap: float = 0.95  # cap when a tool proved the answer; never above the hard cap 0.95
    min_n: int = 5                 # resolved answers needed before memory adjusts confidence
    recall_exact: bool = False     # opt-in: remember exact past statements (memorises answer keys!)

    def validate(self) -> "Config":
        if not (0.0 <= self.clamp_lo < 0.5 < self.clamp_hi <= 1.0):
            raise ConfigError("clamp_lo must be < 0.5 < clamp_hi, both within [0, 1]")
        if not self.mcp_url.startswith("https://"):
            raise ConfigError("mcp_url must be https://")
        for name in ("model_retries", "mcp_retries"):
            if getattr(self, name) < 0:
                raise ConfigError(f"{name} must be >= 0")
        if not (0.5 <= self.idk_threshold <= 1.0) or not (0.5 <= self.risky_cap <= 1.0) or self.min_n < 1:
            raise ConfigError("idk_threshold/risky_cap must be within [0.5, 1] and min_n >= 1")
        if not (0.5 <= self.cited_cap <= 1.0) or not (0.5 <= self.memory_cap <= 1.0):
            raise ConfigError("cited_cap/memory_cap must be within [0.5, 1]")
        if not (0.5 <= self.tool_verified_cap <= 1.0):
            raise ConfigError("tool_verified_cap must be within [0.5, 1]")
        if self.mcp_timeout <= 0 or self.backoff < 0 or self.model_max_tokens < 1:
            raise ConfigError("mcp_timeout/model_max_tokens must be > 0 and backoff >= 0")
        # the hard cap: no setting (file or env) may let a confidence or probability go above 0.95 / below 0.05
        over = {k: HARD_CAP for k in ("clamp_hi", "risky_cap", "cited_cap", "memory_cap", "tool_verified_cap")
                if getattr(self, k) > HARD_CAP}
        if self.clamp_lo < FLOOR:
            over["clamp_lo"] = FLOOR
        return replace(self, **over) if over else self


# Map TOML [section] key -> Config field
_TOML_MAP = {("model", "spec"): "model", ("model", "max_tokens"): "model_max_tokens",
             ("model", "retries"): "model_retries", ("mcp", "url"): "mcp_url",
             ("mcp", "timeout"): "mcp_timeout", ("mcp", "retries"): "mcp_retries",
             ("mcp", "backoff"): "backoff", ("scoring", "clamp_lo"): "clamp_lo",
             ("scoring", "clamp_hi"): "clamp_hi", ("output", "dir"): "out_dir",
             ("brain", "memory_path"): "memory_path", ("brain", "use_memory"): "use_memory",
             ("brain", "critique"): "critique", ("brain", "idk_threshold"): "idk_threshold",
             ("brain", "risky_cap"): "risky_cap", ("brain", "cited_cap"): "cited_cap",
             ("brain", "memory_cap"): "memory_cap", ("brain", "tool_verified_cap"): "tool_verified_cap",
             ("brain", "min_n"): "min_n",
             ("brain", "recall_exact"): "recall_exact"}


def load_config(path: str | Path | None = None, env: dict[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    values: dict = {}
    p = Path(path) if path else DEFAULT_CONFIG_PATH
    if p.exists():
        data = tomllib.loads(p.read_text())
        known = {s for s, _ in _TOML_MAP}
        for section, body in data.items():
            if section not in known:
                raise ConfigError(f"unknown config section [{section}]")
            for key, val in body.items():
                if (section, key) not in _TOML_MAP:
                    raise ConfigError(f"unknown config key {section}.{key}")
                values[_TOML_MAP[(section, key)]] = val
    elif path:
        raise ConfigError(f"config file not found: {p}")
    casts = {f.name: f.type for f in fields(Config)}
    for f in fields(Config):
        ev = env.get("CALIBRATED_ASSISTANT_" + f.name.upper())
        if ev is not None:
            t = casts[f.name]
            if t in ("bool", bool):
                values[f.name] = ev.strip().lower() in ("1", "true", "yes", "on")
            else:
                values[f.name] = int(ev) if t in ("int", int) else float(ev) if t in ("float", float) else ev
    try:
        return Config(**values).validate()
    except TypeError as e:
        raise ConfigError(str(e)) from e
