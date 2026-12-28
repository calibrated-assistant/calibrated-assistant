"""Mail, short reports and relationships (toolkit batch 4, 28 Dec 2026). Drafts only: nothing here sends.

* `triage` sorts messages into: needs_reply, fyi, newsletter, possible_scam (asks for payment, a code or a login with
  urgency, or a sender domain that does not match the brand it names). A suspected scam is never answered.
* Templates: Allan's approved reply templates (templates.json). `fill` refuses a template with a placeholder left
  empty or an unknown field; text outside a template is a draft for Allan, never «within templates».
* `short_report`: a WhatsApp-sized report, at most 5 lines, and `ReportLimiter` keeps to a daily cap and quiet hours.
* Relationships: `Contact` log with the last contact and one next step per person; `due` lists what is due.
Arabic first: every built-in text and template default is Arabic.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path

NEEDS_REPLY, FYI, NEWSLETTER, SCAM = "needs_reply", "fyi", "newsletter", "possible_scam"
LABEL_AR = {NEEDS_REPLY: "بدها رد", FYI: "للعلم", NEWSLETTER: "نشرات", SCAM: "مشبوهة، لا تتعامل معها"}

_URGENT = re.compile(r"urgent|immediately|within 24 hours|account (?:will be )?(?:suspended|locked)|final notice|"
                     r"فوراً|فورا|عاجل|خلال 24 ساعة|سيتم إيقاف|حسابك موقوف", re.I)
_ASKS = re.compile(r"verify your (?:account|identity)|login|log in|password|gift card|wire transfer|bitcoin|"
                   r"one[- ]time code|OTP|bank details|كلمة السر|كود التحقق|رمز التحقق|حوالة|بطاقة هدية|بيانات البنك", re.I)
_NEWS = re.compile(r"unsubscribe|newsletter|إلغاء الاشتراك|نشرة", re.I)
_QUESTION = re.compile(r"\?|؟|please (?:confirm|reply|let me know|send)|can you|could you|هل |ممكن |بتقدر|رجاءً|يرجى", re.I)
_BRANDS = ("paypal", "apple", "google", "microsoft", "amazon", "interactive brokers", "ibkr", "binance", "whop")


@dataclass
class Message:
    sender: str          # "Name <addr@domain>"
    subject: str
    body: str


def _domain(sender: str) -> str:
    m = re.search(r"@([\w.-]+)", sender or "")
    return (m.group(1).lower() if m else "")


def triage(msg: Message) -> tuple[str, str]:
    """(category, reason)."""
    text = f"{msg.subject}\n{msg.body}"
    dom = _domain(msg.sender)
    for b in _BRANDS:
        if b in text.lower() and b.split()[0] not in dom and _ASKS.search(text):
            return SCAM, f"names {b} but comes from {dom or 'no domain'}"
    if _URGENT.search(text) and _ASKS.search(text):
        return SCAM, "urgency plus a request for a login, code or payment"
    if _NEWS.search(text):
        return NEWSLETTER, "unsubscribe link"
    if _QUESTION.search(text):
        return NEEDS_REPLY, "asks something"
    return FYI, "no question"


class TemplateError(ValueError):
    pass


def load_templates(path: Path) -> dict[str, str]:
    p = Path(path)
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}


_SLOT = re.compile(r"\{(\w+)\}")


def fill(templates: dict[str, str], name: str, fields: dict[str, str]) -> str:
    """An approved template with every slot filled from `fields`, and nothing else added."""
    if name not in templates:
        raise TemplateError(f"no approved template «{name}»: this would be a draft for Allan, not a templated reply")
    body = templates[name]
    slots = set(_SLOT.findall(body))
    missing = [s for s in slots if not str(fields.get(s, "")).strip()]
    unknown = [k for k in fields if k not in slots]
    if missing:
        raise TemplateError("empty slots: " + ", ".join(sorted(missing)))
    if unknown:
        raise TemplateError("fields the template does not have: " + ", ".join(sorted(unknown)))
    return _SLOT.sub(lambda m: str(fields[m.group(1)]).strip(), body)


def short_report(title: str, items: list[str], *, max_lines: int = 5) -> str:
    """At most max_lines lines, title included; the rest is counted, never cut mid-line."""
    lines = [title.strip()]
    room = max_lines - 1
    shown = items[:room] if len(items) <= room else items[:room - 1]
    lines += [f"- {x.strip()}" for x in shown]
    if len(items) > len(shown):
        lines.append(f"- و{len(items) - len(shown)} بنود تانية بالتطبيق")
    return "\n".join(lines)


@dataclass
class ReportLimiter:
    per_day: int = 3
    quiet_from: time = time(22, 0)
    quiet_to: time = time(9, 0)
    sent: list[str] = field(default_factory=list)          # ISO datetimes

    def may_send(self, now: datetime) -> tuple[bool, str]:
        t = now.time()
        if t >= self.quiet_from or t < self.quiet_to:
            return False, "quiet hours"
        today = [s for s in self.sent if s[:10] == now.date().isoformat()]
        if len(today) >= self.per_day:
            return False, f"daily cap {self.per_day} reached"
        return True, ""

    def record(self, now: datetime) -> None:
        self.sent.append(now.isoformat(timespec="minutes"))


@dataclass
class Contact:
    name: str
    channel: str = ""
    last_contact: str = ""          # ISO date
    next_step: str = ""
    due: str = ""                   # ISO date
    notes: str = ""


def due(contacts: list[Contact], today: date) -> list[Contact]:
    out = [c for c in contacts if c.next_step and c.due and date.fromisoformat(c.due) <= today]
    return sorted(out, key=lambda c: c.due)


def no_next_step(contacts: list[Contact]) -> list[str]:
    return [c.name for c in contacts if not c.next_step]
