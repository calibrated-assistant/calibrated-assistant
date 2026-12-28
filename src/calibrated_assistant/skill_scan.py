"""Security scan before any skill, script or file enters Othman (Allan's fixed rule, 28 Dec 2026).

A file is REFUSED when it holds:
* a secret: an API key or token shape, a private key block, a password assignment;
* an address for receiving files or mail (an e-mail address in code, an upload/webhook URL);
* a gated command: delete, send, spend, merge, publish/deploy, DNS change, package install, remote download+run.

A refused file is never loaded; the report lists every finding with its line so Allan can decide. Findings in comments
count too: a skill that "only mentions" `rm -rf` in a docstring is still sent to Allan. Standard library only.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from . import policy

MAX_BYTES = 2_000_000

SECRET, RECEIVE, DELETE, SEND, SPEND, MERGE, PUBLISH, DNS, INSTALL, EXEC = (
    "secret", "receive_address", "delete", "send", "spend", "merge", "publish", "dns", "install", "remote_exec")

LABEL_AR = {
    SECRET: "مفتاح أو كلمة سر", RECEIVE: "عنوان لاستلام ملفات أو بريد", DELETE: "أمر حذف", SEND: "أمر إرسال",
    SPEND: "أمر صرف أو دفع", MERGE: "أمر دمج", PUBLISH: "أمر نشر", DNS: "تغيير DNS", INSTALL: "أمر تثبيت",
    EXEC: "تنزيل وتشغيل كود من النت",
}

RULES: tuple[tuple[str, re.Pattern], ...] = (
    # key and token SHAPES live in policy.py only (one security policy); this adds password-style assignments
    (SECRET, re.compile(r"(?i:\b(?:password|passwd|pwd|secret|api[_-]?key|token)\s*[:=]\s*['\"][^'\"\s]{6,}['\"])")),
    (RECEIVE, re.compile(r"[\w.+-]+@[\w-]+\.[A-Za-z]{2,}|(?i:\b(?:webhook|upload|transfer\.sh|file\.io|ngrok|pastebin|"
                         r"requestbin|pipedream)\b)")),
    (DELETE, re.compile(r"(?i)\brm\s+-[a-z]*r|\brmdir\b|\bdel\s+/[sq]|\bRemove-Item\b|shutil\.rmtree|os\.remove|"
                        r"os\.unlink|\.unlink\(|\bDROP\s+(?:TABLE|DATABASE)\b|\bTRUNCATE\s+TABLE\b|"
                        r"\bDELETE\s+FROM\b|requests\.delete|method\s*=\s*['\"]DELETE")),
    (SEND, re.compile(r"(?i)smtplib|\bsendmail\b|send_message|sendMessage|\.send_email|gmail\.users|"
                      r"messages\.send|twilio|whatsapp")),
    (SPEND, re.compile(r"(?i)\bstripe\.|\bpaypal\b|create_order|place_order|\bcharge\(|payment_intent|\bpurchase\(|"
                       r"\bwithdraw\b|transfer_funds")),
    (MERGE, re.compile(r"(?i)\bgit['\",\s]+merge\b|/pulls/\d+/merge|\bgh\s+pr\s+merge\b|merge_pull")),
    (PUBLISH, re.compile(r"(?i)\bgit['\",\s]+push\b|\bnpm\s+publish\b|\btwine\s+upload\b|\bwrangler\s+(?:deploy|publish)\b|"
                         r"\bdocker\s+push\b|\bgh\s+release\s+create\b|\bvercel\s+--prod\b|\bfly\s+deploy\b|"
                         r"\btweet\(|create_tweet|statuses/update")),
    (DNS, re.compile(r"(?i)dns_records|\bnsupdate\b|route53|/zones/[^/\s]+/dns|\bset-dnsclient")),
    (INSTALL, re.compile(r"(?i)\bpip3?\s+install\b|\bnpm\s+(?:i|install)\b|\bapt(?:-get)?\s+install\b|\bbrew\s+install\b|"
                         r"\bchoco\s+install\b|\bwinget\s+install\b|\bcargo\s+install\b|\bgo\s+install\b")),
    (EXEC, re.compile(r"(?i)curl[^|\n]*\|\s*(?:ba|z)?sh\b|wget[^|\n]*\|\s*(?:ba|z)?sh\b|iex\s*\(|Invoke-Expression|"
                      r"\beval\(\s*(?:requests|urllib|httpx)|exec\(\s*(?:requests|urllib|httpx)")),
)


@dataclass
class Finding:
    rule: str
    line: int
    excerpt: str


@dataclass
class ScanResult:
    name: str
    findings: list[Finding] = field(default_factory=list)
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.findings and not self.error


def _redact(s: str) -> str:
    return re.sub(r"([A-Za-z0-9_\-]{4})[A-Za-z0-9_\-]{12,}", r"\1…", policy.redact(s))[:120]


def scan_text(text: str, name: str = "text") -> ScanResult:
    res = ScanResult(name)
    for i, line in enumerate((text or "").splitlines(), 1):
        if policy.secret_kind(line):
            res.findings.append(Finding(SECRET, i, _redact(line.strip())))
        for rule, rx in RULES:
            if rule == SECRET and policy.secret_kind(line):
                continue
            if rx.search(line):
                res.findings.append(Finding(rule, i, _redact(line.strip())))
    return res


def scan_file(path: Path) -> ScanResult:
    p = Path(path)
    try:
        if p.stat().st_size > MAX_BYTES:
            return ScanResult(p.name, error="too_large")
        raw = p.read_bytes()
    except OSError as e:
        return ScanResult(p.name, error=type(e).__name__)
    if b"\x00" in raw[:4096]:
        return ScanResult(p.name, error="binary")           # binaries are never loaded as skills
    return scan_text(raw.decode("utf-8", errors="replace"), p.name)


def scan_tree(root: Path) -> list[ScanResult]:
    return [scan_file(p) for p in sorted(Path(root).rglob("*")) if p.is_file()]


def render(results: list[ScanResult], lang: str = "ar") -> str:
    bad = [r for r in results if not r.ok]
    if not bad:
        return (f"✅ فحص الأمان: {len(results)} ملف نظيف، ما في مفاتيح ولا عناوين استلام ولا أوامر خطرة."
                if lang == "ar" else f"✅ Security scan: {len(results)} file(s) clean.")
    out = [f"⛔ فحص الأمان رفض {len(bad)} من {len(results)} ملف، وما دخل منهم إشي:" if lang == "ar"
           else f"⛔ Security scan refused {len(bad)} of {len(results)} file(s):"]
    for r in bad:
        if r.error:
            out.append(f"- {r.name}: {r.error}")
        for f in r.findings[:10]:
            out.append(f"- {r.name} سطر {f.line}: {LABEL_AR.get(f.rule, f.rule) if lang == 'ar' else f.rule} — {f.excerpt}")
    return "\n".join(out)
