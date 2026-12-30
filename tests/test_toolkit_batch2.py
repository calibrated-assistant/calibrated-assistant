"""Toolkit batch 2 (28 Dec 2026): money and commerce. Acceptance: a leak report from test files whose result is known
(tests/fixtures/commerce/EXPECTED.md) matches it number by number."""
from decimal import Decimal
from pathlib import Path

import pytest

from calibrated_assistant.commerce import invoice, leak, margin, reorder, tables

FIX = Path(__file__).parent / "fixtures" / "commerce"
D = Decimal


def load(name):
    return tables.read_table(FIX / name)


def report():
    return leak.detect(load("orders.csv"), load("deliveries.csv"), load("remittances.csv"), load("payments.csv"),
                       load("returns.csv"), currency="₪")


# ---------------------------------------------------------------- acceptance: leak report = known result

def test_leak_report_matches_the_known_result_number_by_number():
    rep = report()
    got = sorted((x.kind, x.order_id, x.amount) for x in rep.leaks)
    want = sorted([("cod_not_remitted", "A2", D(150)), ("cod_short", "A3", D(50)),
                   ("prepaid_not_captured", "A6", D(90)), ("prepaid_not_captured", "A7", D(50)),
                   ("duplicate_shipping", "A9", D(20)), ("failed_delivery_fee", "A4", D(25)),
                   ("refund_above_order", "A10", D(30)), ("refund_no_restock", "A11", D(95))])
    assert got == want
    assert rep.total() == D(510)
    assert rep.skipped == []
    flagged = {x.order_id for x in rep.leaks}
    assert not flagged & {"A1", "A5", "A8", "A12"}          # paid, cancelled, restocked: no false alarms


def test_every_leak_points_at_its_data_lines():
    rep = report()
    a3 = next(x for x in rep.leaks if x.order_id == "A3")
    assert a3.sources == ["orders.csv:4", "deliveries.csv:4", "remittances.csv:3"]
    out = leak.render(rep)
    assert "510 ₪" in out and "orders.csv:4" in out and "تحويل المندوب أقل" in out


def test_a_missing_file_is_reported_as_not_checked_not_as_clean():
    rep = leak.detect(load("orders.csv"), load("deliveries.csv"))
    assert "prepaid_not_captured" in rep.skipped and "refund_no_restock" in rep.skipped
    assert "ما انفحص" in leak.render(rep)


def test_report_can_be_written_and_read_back(tmp_path):
    rep = report()
    p = tables.write_table(tmp_path / "leaks.csv", leak.rows(rep))
    back = tables.read_table(p)
    assert sum(tables.money(r["amount"]) for r in back) == D(510)
    with pytest.raises(tables.TableError):
        tables.write_table(p, leak.rows(rep))             # never overwrites


def test_excel_input_gives_the_same_result(tmp_path):
    rows = load("orders.csv")
    x = tables.write_table(tmp_path / "orders.xlsx", rows, ["order_id", "date", "total", "payment", "status"])
    xr = tables.read_table(x)
    rep = leak.detect(xr, load("deliveries.csv"), load("remittances.csv"), load("payments.csv"), load("returns.csv"))
    assert rep.total() == D(510)
    assert xr[0]["_src"] == "orders.xlsx:2"


# ---------------------------------------------------------------- money parsing and reconciliation

@pytest.mark.parametrize("raw,val", [("₪1,250.50", "1250.50"), ("١٬٢٥٠", "1250"), ("(30)", "-30"), ("", "0"),
                                     ("3,5", "3.5"), (12, "12")])
def test_money(raw, val):
    assert tables.money(raw) == D(val)


def test_reconcile_finds_differences_gaps_and_duplicates():
    rem = load("remittances.csv")
    orders = [r for r in load("orders.csv") if r["payment"] == "cod" and r["status"] != "cancelled"]
    rc = tables.reconcile(orders, rem, "order_id", "total", "amount")
    assert rc.matched == 3                                  # A1, A9, A11
    assert [k for k, *_ in rc.differences] == ["A3"] and rc.total_difference == D(-50)
    assert sorted(r["order_id"] for r in rc.only_left) == ["A2", "A4"]
    dup = tables.reconcile(load("deliveries.csv"), load("deliveries.csv"), "order_id", "shipping_fee")
    assert any(k == "A9" for k, _ in dup.duplicates)


# ---------------------------------------------------------------- margin guard

def _rows(header, *lines, name="t.csv"):
    keys = header.split(",")
    return [dict(zip(keys, ln.split(",")), _src=f"{name}:{i}") for i, ln in enumerate(lines, 2)]


def test_margin_guard_overcharge_and_losing_sku():
    inv = _rows("supplier,sku,qty,unit_cost,date", "Acme,S1,10,12,2026-12-01", "Acme,S2,5,30,2026-12-02",
                "Acme,S3,4,7,2026-12-02", name="invoices.csv")
    agr = _rows("supplier,sku,agreed_cost", "acme,S1,10", "acme,S2,30", name="agreements.csv")
    prices = _rows("sku,price,fees_pct", "S1,15,10", "S2,40,10", name="prices.csv")
    rep = margin.check(inv, agr, prices, currency="₪")
    over = [a for a in rep.alerts if a.kind == "overcharge"]
    assert [(a.sku, a.amount) for a in over] == [("S1", D(20))]
    assert [a.sku for a in rep.alerts if a.kind == "no_agreement"] == ["S3"]
    losing = [a for a in rep.alerts if a.kind == "losing_sku"]
    assert losing == []
    # S1: 15 - 1.5 fees - 12 cost = 1.5 profit, 10% margin: not losing at min 0, losing at min 15%
    rep15 = margin.check(inv, agr, prices, min_margin_pct=D(15))
    assert [a.sku for a in rep15.alerts if a.kind == "losing_sku"] == ["S1"]
    assert "20 ₪" in margin.render(rep)


# ---------------------------------------------------------------- reorder

def test_reorder_list_is_ranked_by_money_at_risk():
    sales = _rows("date,sku,qty", "2026-12-01,S1,30", "2026-12-30,S1,30", "2026-12-15,S2,90", "2026-12-15,S3,3",
                  name="sales.csv")
    stock = _rows("sku,on_hand,on_order,lead_days,unit_cost,price,pack",
                  "S1,10,0,10,5,9,12", "S2,20,0,10,20,50,1", "S3,50,0,10,5,9,1", name="stock.csv")
    lines = reorder.plan(sales, stock, window_days=30)
    assert [x.sku for x in lines] == ["S2", "S1"]           # S3 has 500 days of cover
    s2 = lines[0]
    # rate 3/day; need 3 x (10 + 7 + 14) - 20 = 73; short during lead = 30 - 20 = 10 units x 30 profit = 300
    assert s2.order_qty == 73 and s2.money_at_risk == D(300)
    s1 = lines[1]
    # rate 2/day; need 2 x 31 - 10 = 52 -> 5 packs of 12 = 60; short 20 - 10 = 10 x 4 = 40
    assert s1.order_qty == 60 and s1.money_at_risk == D(40)
    assert "S2: اطلب 73" in reorder.render(lines, currency="₪")


# ---------------------------------------------------------------- invoices

def _pdf(path, lines):
    from reportlab.pdfgen import canvas
    c = canvas.Canvas(str(path))
    y = 800
    for ln in lines:
        c.drawString(40, y, ln)
        y -= 18
    c.save()
    return path


GOOD = ["ACME Supplies Ltd", "Invoice No: INV-2026-0042", "Date: 2026-12-20", "Description Qty Unit Total",
        "Olive oil 1L 10 32.50 325.00", "Za'atar 500g 4 18.00 72.00", "Subtotal: 397.00", "VAT 17%: 67.49",
        "Total: 464.49"]


def test_invoice_lines_and_sums_from_a_pdf(tmp_path):
    pytest.importorskip("reportlab")
    inv = invoice.read_invoice(_pdf(tmp_path / "good.pdf", GOOD))
    assert inv.number == "INV-2026-0042" and inv.date == "2026-12-20"
    assert [(i.desc, i.qty, i.unit, i.total) for i in inv.items] == [
        ("Olive oil 1L", D(10), D("32.50"), D("325.00")), ("Za'atar 500g", D(4), D("18.00"), D("72.00"))]
    assert inv.subtotal == D("397.00") and inv.tax == D("67.49") and inv.total == D("464.49")
    assert inv.ok and "✅" in invoice.render(inv)


def test_invoice_with_a_wrong_line_is_flagged(tmp_path):
    pytest.importorskip("reportlab")
    bad = list(GOOD)
    bad[4] = "Olive oil 1L 10 32.50 352.00"
    inv = invoice.read_invoice(_pdf(tmp_path / "bad.pdf", bad))
    assert not inv.ok
    assert any("Olive oil" in p for p in inv.problems) and any("subtotal says 397" in p for p in inv.problems)


def test_photos_are_refused_until_ocr_exists(tmp_path, monkeypatch):
    monkeypatch.setenv("OTHMAN_OCR", "0")
    p = tmp_path / "invoice.jpg"
    p.write_bytes(b"\xff\xd8\xff")
    with pytest.raises(tables.TableError, match="ocr"):
        invoice.read_invoice(p)


# ---------------------------------------------------------------- folder runner (chat commands, CLI)

def test_leak_folder_writes_a_new_report_next_to_the_data(tmp_path):
    import shutil
    from calibrated_assistant.commerce import runner
    for f in FIX.glob("*.csv"):
        shutil.copy(f, tmp_path / f.name)
    text, out = runner.leak_folder(tmp_path, currency="₪")
    assert "510 ₪" in text and out is not None and out.name.startswith("report-leak-")
    assert sum(tables.money(r["amount"]) for r in tables.read_table(out)) == D(510)
    text2, out2 = runner.leak_folder(tmp_path, currency="₪")     # the report file is not read as data
    assert "510 ₪" in text2


def test_runner_says_which_file_is_missing(tmp_path):
    from calibrated_assistant.commerce import runner
    assert "orders.csv" in runner.leak_folder(tmp_path)[0]
    assert "sales.csv" in runner.reorder_folder(tmp_path)[0]
