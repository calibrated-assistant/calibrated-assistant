"""MODULE 4b - TOOLS the planner may "look up" with (the calculator in the head).

There is NO web access here on purpose: the practice questions are public, and an agent that googles
the answer tells you nothing about calibration. (Daily-pool questions about the future are different: they
use the separate, allowlisted, read-only `webtool` / `forecast` modules.) Here the assistant has a tiny, safe,
deterministic *verifier*: for statements that are really calculations or fixed facts about
hashes/units, it computes the truth instead of guessing.

`verify()` returns a ToolResult. verdict=True/False means "proved", verdict=None means "this tool
cannot decide, fall back to reasoning".
"""
from __future__ import annotations

import re
from dataclasses import dataclass

MAX_EXP = 10_000
HASH_BYTES = {"sha224": 28, "sha256": 32, "sha384": 48, "sha512": 64, "sha1": 20, "md5": 16}
UNIT_BYTES = {"kib": 1024, "mib": 1024 ** 2, "gib": 1024 ** 3, "kibibyte": 1024, "mebibyte": 1024 ** 2,
              "kb": 1000, "mb": 1000 ** 2, "gb": 1000 ** 3}


@dataclass
class ToolResult:
    verdict: bool | None
    tool: str = ""
    evidence: str = ""


def is_prime(n: int) -> bool:
    if n < 2:
        return False
    if n < 4:
        return True
    if n % 2 == 0:
        return False
    i = 3
    while i * i <= n:
        if n % i == 0:
            return False
        i += 2
    return True


def _smallest_factor(n: int) -> int:
    i = 2
    while i * i <= n:
        if n % i == 0:
            return i
        i += 1
    return n


def verify(statement: str) -> ToolResult:
    s = statement.strip().rstrip(".").replace(",", "")
    if m := re.search(r"remainder when (\d+)\s*\^\s*(\d+) is divided by (\d+) is (\d+)", s, re.I):
        a, b, mod, r = map(int, m.groups())
        if b <= MAX_EXP and mod > 0:
            got = pow(a, b, mod)
            return ToolResult(got == r, "modpow", f"{a}^{b} mod {mod} = {got}")
    if m := re.search(r"\b(\d{1,12}) is (not )?(?:a )?prime(?: number)?\b", s, re.I):
        n = int(m.group(1))
        truth = is_prime(n)
        claim = m.group(2) is None
        ev = f"{n} is prime" if truth else f"{n} = {_smallest_factor(n)} x {n // _smallest_factor(n)}, not prime"
        return ToolResult(truth == claim, "primality", ev)
    if m := re.search(r"\b(sha-?\d+|md5)\b.*?\b(\d+)\s*(bytes|bits)\b", s, re.I):
        name = m.group(1).lower().replace("-", "")
        if name in HASH_BYTES:
            size = HASH_BYTES[name] * (8 if m.group(3).lower() == "bits" else 1)
            return ToolResult(size == int(m.group(2)), "hash_size", f"{name} digest = {size} {m.group(3).lower()}")
    if m := re.search(r"\b1 (kib|mib|gib|kb|mb|gb)\b.*?\b(?:equals?|is|=)\s*(\d+) bytes", s, re.I):
        unit = m.group(1).lower()
        return ToolResult(UNIT_BYTES[unit] == int(m.group(2)), "unit_table", f"1 {unit} = {UNIT_BYTES[unit]} bytes")
    if m := re.fullmatch(r"(?:the value of )?(\d+)\s*(\^|\*\*|\+|-|\*|x|×)\s*(\d+)\s*(?:=|equals|is)\s*(\d+)", s, re.I):
        a, op, b, c = int(m.group(1)), m.group(2), int(m.group(3)), int(m.group(4))
        if op in ("^", "**"):
            if b > MAX_EXP:
                return ToolResult(None)
            got = a ** b
        elif op == "+":
            got = a + b
        elif op == "-":
            got = a - b
        else:
            got = a * b
        return ToolResult(got == c, "arithmetic", f"{a} {op} {b} = {got}")
    # Arabic phrasings of the same deterministic facts (the UI is bilingual).
    if m := re.search(r"(?:العدد\s+)?(\d{1,12})\s+(ليس\s+)?(?:عدد(?:اً)?\s+)?أول[يى]", s):
        n = int(m.group(1))
        truth = is_prime(n)
        claim = m.group(2) is None
        ev = f"{n} is prime" if truth else f"{n} = {_smallest_factor(n)} x {n // _smallest_factor(n)}, not prime"
        return ToolResult(truth == claim, "primality", ev)
    if m := re.search(r"باقي قسمة\s+(\d+)\s*\^\s*(\d+)\s+على\s+(\d+)\s*(?:يساوي|مساو[يى])\s+(\d+)", s):
        a, b, mod, r = map(int, m.groups())
        if b <= MAX_EXP and mod > 0:
            got = pow(a, b, mod)
            return ToolResult(got == r, "modpow", f"{a}^{b} mod {mod} = {got}")
    if m := re.search(r"(sha-?\d+|md5).{0,40}?(\d+)\s*(بايت(?:اً)?|بت(?:اً)?)", s, re.I):
        name = m.group(1).lower().replace("-", "")
        unit = "bytes" if "بايت" in m.group(3) else "bits"
        if name in HASH_BYTES:
            size = HASH_BYTES[name] * (8 if unit == "bits" else 1)
            return ToolResult(size == int(m.group(2)), "hash_size", f"{name} digest = {size} {unit}")
    if m := re.search(r"1\s*(kib|كيبيبايت)\b.*?(\d+)\s*بايت", s, re.I):
        return ToolResult(UNIT_BYTES["kib"] == int(m.group(2)), "unit_table", f"1 KiB = {UNIT_BYTES['kib']} bytes")
    return ToolResult(None)
