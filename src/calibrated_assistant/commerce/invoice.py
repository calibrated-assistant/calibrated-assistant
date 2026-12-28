"""Invoice line items from a text PDF (batch 2), with checks a person can review.

Reads the PDF text (pypdf, then pdftotext), then finds item lines that end with «qty unit_price line_total», and the
subtotal / tax / total lines. Checks: qty x unit = line total for every line; the lines add up to the subtotal;
subtotal + tax = total. A failed check is reported with the line, never silently fixed.

Scanned invoices and photos need OCR, which is not installed: they are refused with that reason, not guessed.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from .tables import TableError, money

ZERO = Decimal("0")
CENT = Decimal("0.01")
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".heic", ".tif", ".tiff", ".bmp", ".gif"}

_NUM = r"-?\d[\d,]*(?:\.\d+)?"
_ITEM = re.compile(rf"^\s*(?P<desc>.*?[^\d\s].*?)\s+(?P<qty>{_NUM})\s+(?:x\s+)?\D{{0,3}}(?P<unit>{_NUM})\s+\D{{0,3}}"
                   rf"(?P<total>{_NUM})\s*$")
_LABELS = {
    "subtotal": re.compile(rf"(?i)^\s*(?:sub-?\s*total|المجموع الفرعي|المجموع قبل الضريبة)\s*[:：]?\s*\D{{0,3}}({_NUM})"),
    "tax": re.compile(rf"(?i)^\s*(?:tax|vat|ضريبة(?: القيمة المضافة)?|الضريبة)\b[^\d\n]*?(?:\d+(?:\.\d+)?\s*%\s*)?[:：]?\s*\D{{0,3}}({_NUM})\s*$"),
    "total": re.compile(rf"(?i)^\s*(?:grand\s+total|total(?:\s+due)?|amount\s+due|الإجمالي|المجموع الكلي|المجموع)\s*[:：]?\s*\D{{0,3}}({_NUM})"),
}
_NUMBER = re.compile(r"(?i)(?:invoice\s*(?:no\.?|number|#)|رقم الفاتورة)\s*[:：#]?\s*([A-Za-z0-9\-/]+)")
_DATE = re.compile(r"(?i)(?:date|التاريخ)\s*[:：]?\s*(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4})")


@dataclass
class Item:
    line_no: int
    desc: str
    qty: Decimal
    unit: Decimal
    total: Decimal

    @property
    def ok(self) -> bool:
        return abs(self.qty * self.unit - self.total) <= CENT


@dataclass
class Invoice:
    source: str
    number: str = ""
    date: str = ""
    items: list[Item] = field(default_factory=list)
    subtotal: Decimal | None = None
    tax: Decimal | None = None
    total: Decimal | None = None
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def pdf_text(path: Path) -> str:
    p = Path(path)
    if p.suffix.lower() in IMAGE_EXT:
        raise TableError("image_needs_ocr")
    text = ""
    try:
        from pypdf import PdfReader
        text = "\n".join((pg.extract_text() or "") for pg in PdfReader(str(p)).pages)
    except Exception:
        text = ""
    if not text.strip() and shutil.which("pdftotext"):
        r = subprocess.run(["pdftotext", "-layout", str(p), "-"], capture_output=True, text=True, timeout=60, check=False)
        text = r.stdout if r.returncode == 0 else ""
    if not text.strip():
        raise TableError("scanned_pdf_needs_ocr")
    return text


def parse_text(text: str, source: str = "invoice") -> Invoice:
    inv = Invoice(source)
    m = _NUMBER.search(text)
    inv.number = m.group(1) if m else ""
    m = _DATE.search(text)
    inv.date = m.group(1) if m else ""
    for i, line in enumerate(text.splitlines(), 1):
        hit = False
        for k, rx in _LABELS.items():
            mm = rx.search(line)
            if mm:
                setattr(inv, k, money(mm.group(1)))
                hit = True
                break
        if hit:
            continue
        mm = _ITEM.match(line)
        if mm and not re.search(r"(?i)\b(qty|quantity|unit|price)\b|الكمية", mm.group("desc")):
            inv.items.append(Item(i, mm.group("desc").strip(), money(mm.group("qty")), money(mm.group("unit")),
                                  money(mm.group("total"))))
    for it in inv.items:
        if not it.ok:
            inv.problems.append(f"line {it.line_no} «{it.desc}»: {it.qty} x {it.unit} = {it.qty * it.unit}, "
                                f"invoice says {it.total}")
    s = sum((it.total for it in inv.items), ZERO)
    if not inv.items:
        inv.problems.append("no item lines found")
    if inv.subtotal is not None and abs(s - inv.subtotal) > CENT:
        inv.problems.append(f"lines add up to {s}, subtotal says {inv.subtotal}")
    base = inv.subtotal if inv.subtotal is not None else s
    if inv.total is not None and abs(base + (inv.tax or ZERO) - inv.total) > CENT:
        inv.problems.append(f"subtotal {base} + tax {inv.tax or ZERO} = {base + (inv.tax or ZERO)}, total says {inv.total}")
    return inv


def read_invoice(path: Path) -> Invoice:
    return parse_text(pdf_text(path), Path(path).name)


def render(inv: Invoice, lang: str = "ar") -> str:
    head = (f"فاتورة {inv.number or 'بلا رقم'} ({inv.date or 'بلا تاريخ'}) من {inv.source}: {len(inv.items)} بند، "
            f"المجموع {inv.total if inv.total is not None else '؟'}" if lang == "ar" else
            f"Invoice {inv.number or '?'} ({inv.date or '?'}) from {inv.source}: {len(inv.items)} lines, total {inv.total}")
    out = [head, ""]
    for it in inv.items:
        out.append(f"- س{it.line_no}: {it.desc} — {it.qty} × {it.unit} = {it.total}" + ("" if it.ok else " ⚠️"))
    out.append("")
    if inv.ok:
        out.append("✅ الحسابات مطابقة: كل سطر، والمجموع الفرعي، والضريبة، والإجمالي." if lang == "ar"
                   else "✅ Every line, the subtotal, the tax and the total add up.")
    else:
        out.append(("⚠️ راجعها قبل ما تعتمدها:" if lang == "ar" else "⚠️ Review before use:"))
        out += [f"- {p}" for p in inv.problems]
    return "\n".join(out)


def rows(inv: Invoice) -> list[dict]:
    return [{"invoice": inv.number, "date": inv.date, "line": it.line_no, "description": it.desc, "qty": it.qty,
             "unit_price": it.unit, "line_total": it.total, "check": "ok" if it.ok else "mismatch"} for it in inv.items]
