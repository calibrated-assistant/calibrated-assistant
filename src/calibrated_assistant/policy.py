"""Othman's security policy: ONE file that every component reads (owner's spec, stage 1, item 3).

Nothing here is configurable at run time: no setting, environment variable, Telegram command or model output can
relax it. Changing it means changing this file in a reviewed pull request. tests/test_policy.py checks that every
path that stores, logs or sends text goes through it, and that no other module keeps its own copy of these rules.

Rules
  1. Secrets are never stored: passwords, payment-card numbers, API keys, tokens, private keys. `secret_kind()`
     names what was found so the refusal can say why; `refuse()` raises; `redact()` masks before anything is logged
     or sent to the owner.
  2. Actions with consequences need the owner's own click in Telegram: send, publish, delete, spend. Any action this
     file does not know is treated the same way (deny by default). Scheduled tasks and the model can never approve.
  3. New capabilities never touch Mizan and never change the package version (it is sent to Mizan by pool.py).
  4. Everything runs on the owner's machine: no paid model, no server.
"""
from __future__ import annotations

import re

# ------------------------------------------------------------------ 1. secrets

_TOKEN_PATTERNS = [
    ("telegram_bot_token", r"\b\d{6,}:[A-Za-z0-9_-]{30,}"),
    ("mizan_key", r"mzk_[A-Za-z0-9._~+/-]+=*"),
    ("groq_key", r"gsk_[A-Za-z0-9]{20,}"),
    ("github_token", r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    ("github_token", r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    ("api_key", r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}"),
    ("api_key", r"\bAKIA[0-9A-Z]{16}\b"),
    ("api_key", r"\bAIza[0-9A-Za-z_-]{35}\b"),
    ("api_key", r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    ("private_key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    ("jwt", r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    ("bearer_token", r"\bBearer\s+[A-Za-z0-9._~+/-]{16,}=*"),
]
TOKEN_RE = re.compile("|".join(f"(?:{p})" for _, p in _TOKEN_PATTERNS))

# "password: x", "pwd=x", "my password is x", «كلمة السر هي x», «الباسورد: x»
_PASSWORD_RE = re.compile(
    r"(?i)(?:\b(?:password|passwd|pwd|passcode|pin(?:\s*code)?)\b\s*(?:[:=]|\bis\b)\s*\S+"
    r"|(?:كلمة\s*(?:ال)?(?:سر|مرور)|(?:ال)?باسورد|(?:ال)?رقم\s*(?:ال)?سري)\s*(?:[:=]|هي|هو)?\s*\S{3,})")

# Generic secret/token/api-key assignments: "token: <val>", "api_key=<val>", «توكن: <val>»
_GENERIC_SECRET_RE = re.compile(
    r"(?i)(?:\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|bot[_-]?token|"
    r"secret[_-]?key|client[_-]?secret|bearer[_-]?token|token|secret)\b"
    r"|(?:ال)?توكن|مفتاح\s*سري)"
    r"\s*[:=]\s*['\"]?(?!\[redacted|none\b|null\b|false\b|true\b|empty\b|unset\b)[^\s'\"`]{8,}['\"]?"
)

# 13 to 19 digits, optional single spaces or dashes between groups; card prefix (2-6) + Luhn check
_CARD_CANDIDATE = re.compile(r"(?<![\d-])(?:\d[ -]?){12,18}\d(?![\d-])")


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d > 4 else d * 2
        total, alt = total + d, not alt
    return total % 10 == 0


def _cards(text: str):
    for m in _CARD_CANDIDATE.finditer(text):
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19 and digits[0] in "23456" and _luhn(digits) and len(set(digits)) > 1:
            yield m


REASONS = {
    "password": ("ما بحفظ كلمات سر أبداً. خلّيها عندك أو بمدير كلمات السر.",
                 "I never store passwords. Keep it in your password manager."),
    "card_number": ("ما بحفظ أرقام بطاقات أبداً.", "I never store card numbers."),
    "private_key": ("ما بحفظ مفاتيح خاصة أبداً.", "I never store private keys."),
}
_DEFAULT_REASON = ("ما بحفظ مفاتيح أو توكنات أبداً. الأسرار مكانها settings.json بس.",
                   "I never store keys or tokens. Secrets belong in settings.json only.")


def secret_kind(text: object) -> str | None:
    """What kind of secret `text` contains, or None. Order: the most specific first."""
    s = str(text or "")
    for kind, pattern in _TOKEN_PATTERNS:
        if re.search(pattern, s):
            return kind
    if _PASSWORD_RE.search(s):
        return "password"
    if _GENERIC_SECRET_RE.search(s):
        return "secret_value"
    if any(True for _ in _cards(s)):
        return "card_number"
    return None


def secret_kinds(text: object) -> list[str]:
    """Return all distinct secret kinds found in `text`, in deterministic order."""
    s = str(text or "")
    found: list[str] = []
    for kind, pattern in _TOKEN_PATTERNS:
        if re.search(pattern, s) and kind not in found:
            found.append(kind)
    if _PASSWORD_RE.search(s) and "password" not in found:
        found.append("password")
    if _GENERIC_SECRET_RE.search(s) and "secret_value" not in found:
        found.append("secret_value")
    if any(True for _ in _cards(s)) and "card_number" not in found:
        found.append("card_number")
    return found


def reason(kind: str, lang: str = "ar") -> str:
    ar, en = REASONS.get(kind, _DEFAULT_REASON)
    return ar if lang == "ar" else en


class SecretRefused(ValueError):
    def __init__(self, kind: str):
        self.kind = kind
        super().__init__(f"refusing to store a secret ({kind})")


def refuse(text: object) -> str:
    """Return the text unchanged, or raise SecretRefused naming what was found."""
    kind = secret_kind(text)
    if kind:
        raise SecretRefused(kind)
    return str(text or "")


def redact(text: object) -> str:
    """Mask every secret before it is logged or shown."""
    s = TOKEN_RE.sub("[redacted]", str(text))
    s = _PASSWORD_RE.sub("[redacted password]", s)
    s = _GENERIC_SECRET_RE.sub("[redacted secret]", s)
    for m in reversed(list(_cards(s))):
        s = s[:m.start()] + "[redacted card]" + s[m.end():]
    return s


# ------------------------------------------------------------------ 2. actions with consequences

READ_ONLY_ACTIONS = frozenset({"read", "search", "list", "draft", "summarize", "remember", "forget_own_fact",
                               "notify_owner"})
OWNER_CLICK_ACTIONS = frozenset({"send", "publish", "delete", "spend", "merge", "deploy", "prices", "partnerships"})
# Allan's fixed gates (27 Dec 2026): each needs his explicit word, every time. Never loosened from a chat or a lesson.
ALLAN_GATES = {
    "send": "الإرسال باسمه خارج القوالب",
    "merge": "الدمج",
    "publish": "النشر",
    "deploy": "النشر على السيرفر",
    "delete": "الحذف",
    "spend": "الصرف",
    "prices": "الأسعار",
    "partnerships": "الشراكات",
}


class ApprovalRequired(PermissionError):
    pass


def needs_owner_click(action: str) -> bool:
    """True for send / publish / delete / spend AND for any action this policy does not know (deny by default)."""
    return action not in READ_ONLY_ACTIONS


def check_action(action: str, *, owner_clicked: bool = False, by: str = "othman") -> None:
    """Raise ApprovalRequired unless the action is read-only or the OWNER clicked approve in Telegram.
    A scheduled task, the model or any other actor can never stand in for the owner's click."""
    if not needs_owner_click(action):
        return
    if by != "owner_telegram_click" or not owner_clicked:
        raise ApprovalRequired(f"'{action}' needs the owner's approval click in Telegram")


# ------------------------------------------------------------------ 3. boundaries for new capabilities

VERSION_LOCK = "1.3"                       # the package version Mizan sees; changes only with the owner's approval
MIZAN_MODULES = frozenset({"mcp_client", "pool"})   # new capabilities must not import these
