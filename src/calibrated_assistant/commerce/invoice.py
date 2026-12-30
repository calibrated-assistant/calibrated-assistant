"""Invoice line items from a text PDF (batch 2), with checks a person can review.

Reads the PDF text (pypdf, then pdftotext), then finds item lines that end with «qty unit_price line_total», and the
subtotal / tax / total lines. Checks: qty x unit = line total for every line; the lines add up to the subtotal;
subtotal + tax = total. A failed check is reported with the line, never silently fixed.

Scanned invoices and photos go through local OCR (`commerce.ocr`, Tesseract ara+eng) when it is installed; the
invoice is then marked `ocr=True` and the report asks for the numbers to be checked against the paper. Without OCR they
are refused with that reason, not guessed.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from . import ocr
from .tables import TableError, money

ZERO = Decimal("0")
CENT = Decimal("0.01")
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".heic", ".tif", ".tiff", ".bmp", ".gif"}

_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫٬−", "01234567890123456789.,-")
_BIDI_MARKS = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]")

_NUM = r"-?\d[\d,]*(?:\.\d+)?"
_CURR = r"(?:[\$€£₪]|شيكل|ش\.ج|ر\.س|د\.أ|ج\.م|ريال|دولار|دينار|USD|EUR|ILS|SAR|JOD)?"
_DATE_VAL = r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}"

_ITEM = re.compile(rf"^\s*(?P<desc>.*?[^\d\s].*?)\s+(?P<qty>{_NUM})\s+(?:x\s+)?\D{{0,3}}(?P<unit>{_NUM})\s+\D{{0,3}}"
                   rf"(?P<total>{_NUM})\s*$")
_ITEM_RTL = re.compile(
    rf"^\s*{_CURR}\s*(?P<n1>{_NUM})\s*{_CURR}\s+{_CURR}\s*(?P<n2>{_NUM})\s*{_CURR}\s+(?:x\s+)?(?P<n3>{_NUM})\s+"
    rf"(?P<desc>.*[\u0600-\u06ff].*?)\s*$",
    re.I,
)

_SUBTOTAL_KW = r"(?:sub-?\s*total|المجموع\s+الفرعي|المجموع\s+قبل\s+الضريبة|المجموع\s+الجزئي)"
_TAX_KW = r"(?:tax|vat|ضريبة(?:\s+القيمة\s+المضافة)?|الضريبة)"
_TOTAL_KW = r"(?:grand\s+total|total(?:\s+due)?|amount\s+due|الإجمالي|الاجمالي|المجموع\s+الكلي|المجموع\s+النهائي|المجموع)"

_LABELS = {
    "subtotal": (
        re.compile(rf"(?i)^\s*{_SUBTOTAL_KW}\s*[:：]?\s*(?:{_CURR}\s*)?\D{{0,3}}({_NUM})\s*{_CURR}\s*$"),
        re.compile(rf"(?i)^\s*(?:{_CURR}\s*)?({_NUM})\s*{_CURR}\s*[:：]?\s*{_SUBTOTAL_KW}\s*$"),
    ),
    "tax": (
        re.compile(
            rf"(?i)^\s*{_TAX_KW}\b[^\d\n]*?(?:\d+(?:\.\d+)?\s*%\s*)?[:：]?\s*(?:{_CURR}\s*)?\D{{0,3}}({_NUM})\s*{_CURR}\s*$"
        ),
        re.compile(
            rf"(?i)^\s*(?:\d+(?:\.\d+)?\s*%\s*)?(?:{_CURR}\s*)?({_NUM})\s*{_CURR}\s*(?:\d+(?:\.\d+)?\s*%\s*)?[:：]?\s*{_TAX_KW}(?:\s*\d+(?:\.\d+)?\s*%)?\s*$"
        ),
    ),
    "total": (
        re.compile(rf"(?i)^\s*{_TOTAL_KW}\s*[:：]?\s*(?:{_CURR}\s*)?\D{{0,3}}({_NUM})\s*{_CURR}\s*$"),
        re.compile(rf"(?i)^\s*(?:{_CURR}\s*)?({_NUM})\s*{_CURR}\s*[:：]?\s*{_TOTAL_KW}\s*$"),
    ),
}

_NUMBER_LTR = re.compile(r"(?i)(?:invoice[ \t]*(?:no\.?|number|#)|رقم[ \t]+الفاتورة|فاتورة[ \t]+رقم)[ \t]*[:：#]?[ \t]*([A-Za-z0-9\-/]+)")
_NUMBER_RTL = re.compile(r"(?im)(?:^|[ \t])([A-Za-z0-9\-/]*\d[A-Za-z0-9\-/]*)[ \t]*[:：#]?[ \t]*(?:رقم[ \t]+الفاتورة|فاتورة[ \t]+رقم)")

_DATE_LTR = re.compile(rf"(?i)(?:date|التاريخ|تاريخ(?:[ \t]+الفاتورة)?)[ \t]*[:：]?[ \t]*({_DATE_VAL})")
_DATE_RTL = re.compile(rf"(?i)({_DATE_VAL})[ \t]*[:：]?[ \t]*(?:التاريخ|تاريخ(?:[ \t]+الفاتورة)?)")


def normalize_ocr_text(text: str) -> str:
    """Normalise Arabic-Indic digits, Arabic decimal/thousands marks and invisible bidi marks."""
    return _BIDI_MARKS.sub("", (text or "").translate(_AR_DIGITS))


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
    ocr: bool = False        # text came from OCR: a digit can be misread, so the report says to check the paper
    ocr_cut: bool = False    # a scanned PDF longer than ocr.MAX_PAGES: only the first pages were read

    @property
    def ok(self) -> bool:
        return not self.problems


def _text_layer(p: Path) -> str:
    text = ""
    try:
        from pypdf import PdfReader
        text = "\n".join((pg.extract_text() or "") for pg in PdfReader(str(p)).pages)
    except Exception:
        text = ""
    if not text.strip() and shutil.which("pdftotext"):
        r = subprocess.run(["pdftotext", "-layout", str(p), "-"], capture_output=True, text=True, timeout=60, check=False)
        text = r.stdout if r.returncode == 0 else ""
    return text


def read_text(path: Path) -> tuple[str, bool, bool]:
    """(text, from_ocr, cut). A text PDF is read directly; a photo or a scanned PDF goes through local OCR if installed."""
    p = Path(path)
    if p.suffix.lower() in IMAGE_EXT:
        return ocr.image_text(p), True, False
    text = _text_layer(p)
    if text.strip():
        return text, False, False
    text, cut = ocr.scanned_pdf_text(p)
    return text, True, cut


def pdf_text(path: Path) -> str:
    return read_text(path)[0]


def parse_text(text: str, source: str = "invoice") -> Invoice:
    norm = normalize_ocr_text(text)
    inv = Invoice(source)
    m = _NUMBER_LTR.search(norm) or _NUMBER_RTL.search(norm)
    inv.number = m.group(1) if m else ""
    m = _DATE_LTR.search(norm) or _DATE_RTL.search(norm)
    inv.date = m.group(1) if m else ""
    for i, line in enumerate(norm.splitlines(), 1):
        hit = False
        for k, rxs in _LABELS.items():
            for rx in rxs:
                mm = rx.search(line)
                if mm:
                    setattr(inv, k, money(mm.group(1)))
                    hit = True
                    break
            if hit:
                break
        if hit:
            continue
        mm = _ITEM.match(line)
        if mm and not re.search(r"(?i)\b(qty|quantity|unit|price)\b|الكمية|السعر", mm.group("desc")):
            inv.items.append(Item(i, mm.group("desc").strip(), money(mm.group("qty")), money(mm.group("unit")),
                                  money(mm.group("total"))))
            continue
        mm = _ITEM_RTL.match(line)
        if mm and not re.search(r"(?i)\b(qty|quantity|unit|price)\b|الكمية|السعر", mm.group("desc")):
            n1, n2, n3 = money(mm.group("n1")), money(mm.group("n2")), money(mm.group("n3"))
            if abs(n3 * n2 - n1) <= CENT:
                qty, unit, total = n3, n2, n1
            elif abs(n1 * n2 - n3) <= CENT:
                qty, unit, total = n1, n2, n3
            else:
                qty, unit, total = n3, n2, n1
            inv.items.append(Item(i, mm.group("desc").strip(), qty, unit, total))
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
    text, from_ocr, cut = read_text(path)
    inv = parse_text(text, Path(path).name)
    inv.ocr, inv.ocr_cut = from_ocr, cut
    return inv


def render(inv: Invoice, lang: str = "ar") -> str:
    head = (f"فاتورة {inv.number or 'بلا رقم'} ({inv.date or 'بلا تاريخ'}) من {inv.source}: {len(inv.items)} بند، "
            f"المجموع {inv.total if inv.total is not None else '؟'}" if lang == "ar" else
            f"Invoice {inv.number or '?'} ({inv.date or '?'}) from {inv.source}: {len(inv.items)} lines, total {inv.total}")
    out = [head, ""]
    for it in inv.items:
        out.append(f"- س{it.line_no}: {it.desc} — {it.qty} × {it.unit} = {it.total}" + ("" if it.ok else " ⚠️"))
    out.append("")
    if inv.ocr:
        out.append("🔎 انقرت بالـOCR من صورة، فقارن الأرقام مع الورقة قبل ما تعتمدها." if lang == "ar"
                   else "🔎 Read by OCR from an image: compare the numbers with the paper before use.")
        if inv.ocr_cut:
            out.append(f"✂️ قريت أول {ocr.MAX_PAGES} صفحات بس." if lang == "ar"
                       else f"✂️ Only the first {ocr.MAX_PAGES} pages were read.")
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
