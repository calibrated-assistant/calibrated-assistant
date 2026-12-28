"""Supplier margin guard (batch 2): invoices vs the agreed price, and SKUs that lose money.

* overcharge: an invoice line whose unit cost is above the agreed cost for that supplier and SKU -> (diff x qty).
* no_agreement: an invoiced SKU with no agreed price on file (listed, not counted as money lost).
* losing_sku: selling price minus fees minus the LAST invoiced unit cost is below the minimum margin (default 0).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from .leak import _amt, _f
from .tables import money

ZERO = Decimal("0")


@dataclass
class Alert:
    kind: str
    sku: str
    amount: Decimal
    sources: list[str]
    note: str = ""


@dataclass
class MarginReport:
    alerts: list[Alert] = field(default_factory=list)
    currency: str = ""

    def overcharged(self) -> Decimal:
        return sum((a.amount for a in self.alerts if a.kind == "overcharge"), ZERO)


def check(invoices: list[dict], agreements: list[dict], prices: list[dict] | None = None, *,
          min_margin_pct: Decimal = ZERO, currency: str = "") -> MarginReport:
    rep = MarginReport(currency=currency)
    agreed = {(_f(a, "supplier", "المورد").lower(), _f(a, "sku", "الصنف")): a for a in agreements}
    last_cost: dict[str, tuple[str, Decimal, str]] = {}
    for inv in invoices:
        sup, sku = _f(inv, "supplier", "المورد"), _f(inv, "sku", "الصنف")
        qty = money(_f(inv, "qty", "quantity", "الكمية"))
        cost = money(_f(inv, "unit_cost", "unit_price", "سعر_الوحدة"))
        date = _f(inv, "date", "التاريخ")
        if sku and (sku not in last_cost or date >= last_cost[sku][0]):
            last_cost[sku] = (date, cost, inv["_src"])
        a = agreed.get((sup.lower(), sku))
        if a is None:
            rep.alerts.append(Alert("no_agreement", sku, ZERO, [inv["_src"]], sup))
            continue
        ac = money(_f(a, "agreed_cost", "unit_cost", "السعر_المتفق"))
        if cost > ac:
            rep.alerts.append(Alert("overcharge", sku, (cost - ac) * qty, [inv["_src"], a["_src"]],
                                    f"{sup}: {cost} > {ac} x {qty}"))
    for p in prices or []:
        sku = _f(p, "sku", "الصنف")
        if sku not in last_cost:
            continue
        price = money(_f(p, "price", "selling_price", "سعر_البيع"))
        fees = price * money(_f(p, "fees_pct", "fee_pct", "عمولة_%")) / Decimal("100") + money(_f(p, "fees", "عمولة"))
        profit = price - fees - last_cost[sku][1]
        pct = (profit / price * 100) if price else Decimal("-100")
        if pct < min_margin_pct:
            rep.alerts.append(Alert("losing_sku", sku, profit, [p["_src"], last_cost[sku][2]],
                                    f"margin {pct.quantize(Decimal('0.1'))}%"))
    return rep


LABEL_AR = {"overcharge": "سعر فاتورة أعلى من الاتفاق", "no_agreement": "صنف بالفاتورة بلا سعر متفق عليه",
            "losing_sku": "صنف بيخسر أو تحت الهامش الأدنى"}


def render(rep: MarginReport, lang: str = "ar") -> str:
    cur = rep.currency
    over = [a for a in rep.alerts if a.kind == "overcharge"]
    lose = [a for a in rep.alerts if a.kind == "losing_sku"]
    none = [a for a in rep.alerts if a.kind == "no_agreement"]
    out = [f"حارس الهامش: {_amt(rep.overcharged(), cur)} زيادة بالفواتير عن الاتفاق، و{len(lose)} صنف بيخسر."
           if lang == "ar" else f"Margin guard: {_amt(rep.overcharged(), cur)} overcharged, {len(lose)} losing SKUs."]
    for title, items in ((LABEL_AR["overcharge"], over), (LABEL_AR["losing_sku"], lose), (LABEL_AR["no_agreement"], none)):
        if items:
            out += ["", f"{title}:"]
            for a in items[:30]:
                amt = f"{_amt(a.amount, cur)} " if a.kind != "no_agreement" else ""
                out.append(f"- {a.sku}: {amt}({a.note}) — " + "، ".join(a.sources))
    return "\n".join(out)
