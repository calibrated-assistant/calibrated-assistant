"""Minimal MCP client with a hard tool allowlist, retries and a raw transcript.

LEARNING NOTE - what is MCP?
  MCP (Model Context Protocol) lets a program discover and call "tools" on a server.
  Over HTTP it is just JSON-RPC: you POST {"jsonrpc":"2.0","id":1,"method":...,"params":...}
  and read back JSON. The calls we use are:
    initialize  -> say hello, agree on a protocol version
    tools/list  -> ask the server which tools it offers (always do this first)
    tools/call  -> run one tool with arguments
  We write it by hand here so you can see there is no magic.
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import httpx

from .retry import RetryableError, with_retries

log = logging.getLogger(__name__)

MCP_URL = "https://qants.fyi/mcp"
PROTOCOL_VERSION = "2025-03-26"

# SAFETY: an allowlist. The agent can only call read-only tools plus the practice
# test (mizan_try). Anything else is refused *in our code*, before any network call.
# mizan_check (writes to the live public ledger) and mizan_issue_key (creates an
# API key) are deliberately blocked here. See docs/REGISTRATION_PLAN.md for the
# separate, guarded path that is used only after the owner explicitly approves.
ALLOWED_TOOLS = frozenset({"search_agents", "get_agent", "mizan_pool", "mizan_status",
                           "mizan_get_passport", "trust_check", "mizan_certificate", "mizan_try"})
FORBIDDEN_TOOLS = frozenset({"mizan_check", "mizan_issue_key"})


class ToolNotAllowed(RuntimeError):
    """Raised before any network call when code asks for a tool outside the allowlist."""


class McpError(RuntimeError):
    """A permanent (non-retryable) MCP failure."""


def _parse_body(text: str) -> dict:
    text = text.strip()
    if text.startswith("{"):
        return json.loads(text)
    # Servers may answer with Server-Sent Events: take the last "data:" JSON payload.
    datas = re.findall(r"^data:\s*(\{.*\})\s*$", text, re.M)
    if not datas:
        raise McpError(f"unparseable MCP response: {text[:200]!r}")
    return json.loads(datas[-1])


class McpClient:
    def __init__(self, url: str = MCP_URL, client_name: str = "calibrated-assistant",
                 client_version: str = "0.1.0", timeout: float = 30.0, retries: int = 3,
                 backoff: float = 1.0, transport: httpx.BaseTransport | None = None,
                 sleep=time.sleep, allowed: frozenset[str] = ALLOWED_TOOLS):
        self.url, self.client_name, self.client_version = url, client_name, client_version
        self.retries, self.backoff, self._sleep = retries, backoff, sleep
        self.allowed = allowed  # only scripts/register_and_check.py ever widens this, and only after approval
        self.transcript: list[dict[str, Any]] = []  # every request/response, saved with each run
        self._id = 0
        self._session: str | None = None
        self._http = httpx.Client(timeout=timeout, transport=transport)

    def close(self) -> None:
        self._http.close()

    def _post(self, payload: dict, entry: dict) -> httpx.Response:
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": PROTOCOL_VERSION}
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        try:
            r = self._http.post(self.url, json=payload, headers=headers)
        except (httpx.TimeoutException, httpx.TransportError) as e:
            entry.setdefault("attempts", []).append(f"{type(e).__name__}: {e}")
            raise RetryableError(f"{type(e).__name__}: {e}") from e
        entry.setdefault("attempts", []).append(f"HTTP {r.status_code}")
        if r.status_code in (429, 500, 502, 503, 504):
            ra = r.headers.get("retry-after")
            raise RetryableError(f"HTTP {r.status_code}", float(ra) if ra and ra.isdigit() else None)
        return r

    def _rpc(self, method: str, params: dict | None = None, *, notify: bool = False,
             retry: bool = True) -> dict | None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        if not notify:
            self._id += 1
            payload["id"] = self._id
        entry: dict[str, Any] = {"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "url": self.url, "request": payload}
        self.transcript.append(entry)
        log.debug("MCP -> %s", method)
        try:
            r = with_retries(lambda: self._post(payload, entry), retries=self.retries if retry else 0,
                             backoff=self.backoff, sleep=self._sleep, what=f"MCP {method}")
        except RetryableError as e:
            entry["error"] = str(e)
            raise McpError(f"{method} failed after retries: {e}") from e
        entry["http_status"], entry["response_raw"] = r.status_code, r.text
        if sid := r.headers.get("mcp-session-id"):
            self._session = sid
        if notify:
            return None
        if r.status_code >= 400:
            entry["error"] = f"HTTP {r.status_code}"
            raise McpError(f"{method}: HTTP {r.status_code}: {r.text[:200]}")
        body = _parse_body(r.text)
        if "error" in body:
            entry["error"] = json.dumps(body["error"])
            raise McpError(f"{method}: JSON-RPC error: {body['error']}")
        return body["result"]

    def initialize(self) -> dict:
        res = self._rpc("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                       "clientInfo": {"name": self.client_name, "version": self.client_version}})
        self._rpc("notifications/initialized", notify=True)
        return res or {}

    def list_tools(self) -> list[dict]:
        return (self._rpc("tools/list", {}) or {}).get("tools", [])

    def call_tool(self, name: str, arguments: dict | None = None, *, retry: bool = True) -> dict:
        """Call an allowlisted tool and return its parsed JSON payload.

        Pass retry=False for anything that STORES data (e.g. submitting probabilities):
        retrying could store it twice.
        """
        if name not in self.allowed:
            raise ToolNotAllowed(f"tool {name!r} is not allowed for this assistant")
        res = self._rpc("tools/call", {"name": name, "arguments": arguments or {}}, retry=retry) or {}
        text = "".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
        if res.get("isError"):
            raise McpError(f"tool {name} returned isError: {text[:300]}")
        try:
            return json.loads(text)
        except json.JSONDecodeError as e:
            raise McpError(f"tool {name} returned non-JSON text: {text[:200]!r}") from e
