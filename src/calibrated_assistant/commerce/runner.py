"""Run a commerce tool on a folder of files (batch 2): the chat commands and the CLI call these.

Files are found by name inside ONE folder (no sub-folders, no paths outside it): orders*, deliveries*, remittances*,
payments*, returns* for the leak report; invoices*, agreements*, prices* for the margin guard; sales*, stock* for the
reorder list. A report is written next to the data as a NEW file (never overwriting), and the chat reply is the
summary. Nothing is uploaded or sent.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from . import invoice, leak, margin, reorder, tables

TABLE_EXT = (".csv", ".tsv", ".xlsx", ".xlsm")


def _find(folder: Path, *prefixes: str) -> Path | None:
    for p in sorted(Path(folder).iterdir()):
        if p.is_file() and not p.is_symlink() and p.suffix.lower() in TABLE_EXT and p.stem.lower().startswith(prefixes) \
                and not p.stem.lower().startswith("report"):
            return p
    return None


def _load(folder: Path, *prefixes: str) -> list[dict] | None:
    p = _find(folder, *prefixes)
    return tables.read_table(p) if p else None


def _out(folder: Path, name: str) -> Path:
    base = Path(folder) / f"report-{name}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    p, i = base.with_suffix(".csv"), 2
    while p.exists():                                    # never overwrite: a second run in the same second gets -2
        p, i = Path(f"{base}-{i}.csv"), i + 1
    return p


def leak_folder(folder: Path, *, currency: str = "", lang: str = "ar") -> tuple[str, Path | None]:
    orders = _load(folder, "orders", "طلبات")
    if orders is None:
        return ("ما لقيت ملف الطلبات (orders.csv) بالمجلد." if lang == "ar" else "No orders file in the folder."), None
    rep = leak.detect(orders, _load(folder, "deliveries", "shipments", "توصيل"), _load(folder, "remittances", "cod", "تحويلات"),
                      _load(folder, "payments", "captures", "دفعات"), _load(folder, "returns", "مرتجعات"), currency=currency)
    out = tables.write_table(_out(folder, "leak"), leak.rows(rep)) if rep.leaks else None
    return leak.render(rep, lang), out


def margin_folder(folder: Path, *, currency: str = "", lang: str = "ar", min_margin_pct=0) -> tuple[str, Path | None]:
    inv, agr = _load(folder, "invoices", "فواتير"), _load(folder, "agreements", "contract", "اتفاق")
    if inv is None or agr is None:
        return ("بلزمني ملف الفواتير (invoices.csv) وملف الأسعار المتفق عليها (agreements.csv)." if lang == "ar"
                else "Needs invoices and agreements files."), None
    from decimal import Decimal
    rep = margin.check(inv, agr, _load(folder, "prices", "أسعار"), min_margin_pct=Decimal(str(min_margin_pct)),
                       currency=currency)
    rows = [{"kind": a.kind, "sku": a.sku, "amount": a.amount, "note": a.note, "sources": " | ".join(a.sources)}
            for a in rep.alerts]
    out = tables.write_table(_out(folder, "margin"), rows) if rows else None
    return margin.render(rep, lang), out


def reorder_folder(folder: Path, *, currency: str = "", lang: str = "ar") -> tuple[str, Path | None]:
    sales, stock = _load(folder, "sales", "مبيعات"), _load(folder, "stock", "inventory", "مخزون")
    if sales is None or stock is None:
        return ("بلزمني ملف المبيعات (sales.csv) وملف المخزون (stock.csv)." if lang == "ar"
                else "Needs sales and stock files."), None
    lines = reorder.plan(sales, stock)
    rows = [{"sku": x.sku, "order_qty": x.order_qty, "daily_rate": x.rate, "cover_days": x.cover_days,
             "money_at_risk": x.money_at_risk, "order_cost": x.order_cost, "source": x.sources[0]} for x in lines]
    out = tables.write_table(_out(folder, "reorder"), rows) if rows else None
    return reorder.render(lines, lang, currency), out


def invoice_file(path: Path, *, lang: str = "ar") -> tuple[str, Path | None]:
    try:
        inv = invoice.read_invoice(path)
    except tables.TableError as e:
        why = {"image_needs_ocr": "هاي صورة، وقراءة الصور بدها أداة OCR مش مركّبة لسا.",
               "scanned_pdf_needs_ocr": "هاد PDF ممسوح ضوئياً بلا نص، وبدو أداة OCR مش مركّبة لسا.",
               "image_format_not_supported": "صيغة الصورة هاي (مثل HEIC) ما بتنقرا، ابعتها JPG أو PNG.",
               "ocr_failed": "حاولت أقرأ الصورة بالـOCR وما زبطت، ابعت نسخة أوضح.",
               "ocr_no_text": "الـOCR ما لقى نص بالصورة، ابعت نسخة أوضح."}.get(str(e), str(e))
        return why, None
    out = tables.write_table(_out(Path(path).parent, f"invoice-{Path(path).stem}"), invoice.rows(inv)) \
        if inv.items else None
    return invoice.render(inv, lang), out
