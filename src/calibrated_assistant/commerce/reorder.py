"""Reorder brain (batch 2): what to order now, ranked by the money a stock-out would lose.

For each SKU: daily rate = units sold in the window / window days; cover = on_hand + on_order;
reorder point = rate x (lead_days + safety_days). Below it -> order qty = rate x (lead_days + safety_days + cycle_days)
- cover, rounded up to the pack size. Money at risk = gross profit per unit x units short during the lead time.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_CEILING, Decimal

from .leak import _amt, _f
from .tables import money

ZERO = Decimal("0")


@dataclass
class Line:
    sku: str
    order_qty: int
    rate: Decimal
    cover_days: Decimal
    money_at_risk: Decimal
    order_cost: Decimal
    sources: list[str]


def _d(s: str) -> date | None:
    try:
        return date.fromisoformat(s[:10])
    except (TypeError, ValueError):
        return None


def plan(sales: list[dict], stock: list[dict], *, window_days: int | None = None, safety_days: int = 7,
         cycle_days: int = 14) -> list[Line]:
    sold: dict[str, Decimal] = {}
    days = [d for d in (_d(_f(s, "date", "التاريخ")) for s in sales) if d]
    window = window_days or (((max(days) - min(days)).days + 1) if days else 30)
    for s in sales:
        sku = _f(s, "sku", "الصنف")
        sold[sku] = sold.get(sku, ZERO) + money(_f(s, "qty", "quantity", "الكمية"))
    out = []
    for st in stock:
        sku = _f(st, "sku", "الصنف")
        rate = sold.get(sku, ZERO) / Decimal(window)
        cover = money(_f(st, "on_hand", "المخزون")) + money(_f(st, "on_order", "قيد_الطلب"))
        lead = int(money(_f(st, "lead_days", "مدة_التوريد")) or 0)
        pack = max(1, int(money(_f(st, "pack", "pack_size", "العبوة")) or 1))
        cost = money(_f(st, "unit_cost", "التكلفة"))
        price = money(_f(st, "price", "سعر_البيع"))
        if rate <= 0:
            continue
        rop = rate * (lead + safety_days)
        if cover >= rop:
            continue
        need = rate * (lead + safety_days + cycle_days) - cover
        qty = int(math.ceil(float((need / pack).to_integral_value(rounding=ROUND_CEILING)))) * pack
        short = max(ZERO, rate * lead - cover)
        out.append(Line(sku, qty, rate.quantize(Decimal("0.01")), (cover / rate).quantize(Decimal("0.1")),
                        (short * (price - cost)).quantize(Decimal("0.01")), (cost * qty).quantize(Decimal("0.01")),
                        [st["_src"]]))
    out.sort(key=lambda x: (-x.money_at_risk, x.sku))
    return out


def render(lines: list[Line], lang: str = "ar", currency: str = "") -> str:
    if not lines:
        return "ما في صنف لازم ينطلب هلأ." if lang == "ar" else "Nothing needs ordering now."
    total = sum((x.order_cost for x in lines), ZERO)
    out = [f"قائمة الطلب: {len(lines)} صنف، تكلفتها {_amt(total, currency)}، مرتبة حسب المال اللي بيضيع لو خلص المخزون."
           if lang == "ar" else f"Reorder list: {len(lines)} SKUs, cost {_amt(total, currency)}, ranked by money at risk."]
    for i, x in enumerate(lines, 1):
        out.append(f"{i}) {x.sku}: اطلب {x.order_qty} — بيكفي {x.cover_days} يوم — بخطر {_amt(x.money_at_risk, currency)}"
                   f" — {x.sources[0]}" if lang == "ar" else
                   f"{i}) {x.sku}: order {x.order_qty} — covers {x.cover_days} days — at risk "
                   f"{_amt(x.money_at_risk, currency)} — {x.sources[0]}")
    return "\n".join(out)
