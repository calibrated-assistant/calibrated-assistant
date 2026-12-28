"""Cash leak detector (batch 2): orders, deliveries, courier remittances, payment captures and returns.

Each leak names the order, the money lost and the data lines it rests on, so Allan (or the merchant) can open the
exact row. Rules, in the order they are reported:

1. cod_not_remitted   cash-on-delivery order delivered, no courier remittance at all          -> order total
2. cod_short          delivered COD order remitted for less than its total                       -> total - remitted
3. prepaid_not_captured  prepaid order (not cancelled) with no capture, or a short one            -> total - captured
4. duplicate_shipping the same delivery (order, status, fee) charged more than once              -> each extra fee
5. failed_delivery_fee shipping paid for a delivery that failed or came back                     -> the fee
6. refund_above_order refund larger than the order total                                         -> refund - total
7. refund_no_restock  refunded return whose item was not put back in stock                       -> item cost

A rule that has no input file is skipped and listed as «ما انفحص», never reported as clean.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from .tables import money

ZERO = Decimal("0")
COD = {"cod", "cash", "cash on delivery", "الدفع عند الاستلام", "كاش", "نقدي", "عند الاستلام"}
DELIVERED = {"delivered", "تم التوصيل", "مسلم", "تسلم", "وصل"}
FAILED = {"failed", "returned", "rto", "return to origin", "فشل", "مرتجع", "رجع", "ما وصل"}
CANCELLED = {"cancelled", "canceled", "ملغي", "ملغى"}
NO = {"no", "n", "false", "0", "لا", "لأ", "مش مرجع"}

KINDS = ("cod_not_remitted", "cod_short", "prepaid_not_captured", "duplicate_shipping", "failed_delivery_fee",
         "refund_above_order", "refund_no_restock")
LABEL_AR = {
    "cod_not_remitted": "دفع عند الاستلام انسلّم وما انحوّل", "cod_short": "تحويل المندوب أقل من قيمة الطلب",
    "prepaid_not_captured": "طلب مدفوع مسبقاً والدفعة ما وصلت أو ناقصة", "duplicate_shipping": "شحن انحسب مرتين",
    "failed_delivery_fee": "رسوم شحن على توصيل فشل أو رجع", "refund_above_order": "استرجاع أكبر من قيمة الطلب",
    "refund_no_restock": "مرتجع انرد مصاريه والبضاعة ما رجعت للمخزون",
}


def _f(row: dict, *names: str) -> str:
    for n in names:
        if n in row and str(row[n]).strip():
            return str(row[n]).strip()
    return ""


def _low(s: str) -> str:
    return (s or "").strip().lower()


@dataclass
class Leak:
    kind: str
    order_id: str
    amount: Decimal
    sources: list[str]
    note: str = ""


@dataclass
class LeakReport:
    leaks: list[Leak] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    orders: int = 0
    currency: str = ""

    def total(self, kind: str | None = None) -> Decimal:
        return sum((x.amount for x in self.leaks if kind is None or x.kind == kind), ZERO)

    def by_kind(self) -> dict[str, tuple[int, Decimal]]:
        return {k: (sum(1 for x in self.leaks if x.kind == k), self.total(k)) for k in KINDS
                if any(x.kind == k for x in self.leaks)}


def detect(orders: list[dict], deliveries: list[dict] | None = None, remittances: list[dict] | None = None,
           payments: list[dict] | None = None, returns: list[dict] | None = None, *, currency: str = "") -> LeakReport:
    rep = LeakReport(orders=len(orders), currency=currency)
    od: dict[str, dict] = {}
    for o in orders:
        oid = _f(o, "order_id", "order", "id", "رقم_الطلب")
        if oid:
            od[oid] = o

    def total(o):
        return money(_f(o, "total", "amount", "order_total", "المجموع"))

    def is_cod(o):
        return _low(_f(o, "payment", "payment_method", "طريقة_الدفع")) in COD

    def cancelled(o):
        return _low(_f(o, "status", "الحالة")) in CANCELLED

    dl_by: dict[str, list[dict]] = {}
    for d in deliveries or []:
        dl_by.setdefault(_f(d, "order_id", "order", "رقم_الطلب"), []).append(d)
    rem_by: dict[str, list[dict]] = {}
    for r in remittances or []:
        rem_by.setdefault(_f(r, "order_id", "order", "رقم_الطلب"), []).append(r)
    pay_by: dict[str, list[dict]] = {}
    for p in payments or []:
        pay_by.setdefault(_f(p, "order_id", "order", "رقم_الطلب"), []).append(p)

    # 1-2: COD remittance
    if deliveries is None or remittances is None:
        rep.skipped += ["cod_not_remitted", "cod_short"]
    else:
        for oid, o in od.items():
            if not is_cod(o) or cancelled(o):
                continue
            dels = dl_by.get(oid, [])
            delivered = [d for d in dels if _low(_f(d, "status", "الحالة")) in DELIVERED]
            if not delivered:
                continue
            rems = rem_by.get(oid, [])
            got = sum((money(_f(r, "amount", "remitted", "المبلغ")) for r in rems), ZERO)
            srcs = [o["_src"], delivered[0]["_src"]] + [r["_src"] for r in rems]
            if not rems:
                rep.leaks.append(Leak("cod_not_remitted", oid, total(o), srcs))
            elif got < total(o):
                rep.leaks.append(Leak("cod_short", oid, total(o) - got, srcs, f"{got} of {total(o)}"))
    # 3: prepaid capture
    if payments is None:
        rep.skipped.append("prepaid_not_captured")
    else:
        for oid, o in od.items():
            if is_cod(o) or cancelled(o):
                continue
            ps = pay_by.get(oid, [])
            got = sum((money(_f(p, "amount", "captured", "المبلغ")) for p in ps), ZERO)
            if got < total(o):
                rep.leaks.append(Leak("prepaid_not_captured", oid, total(o) - got, [o["_src"]] + [p["_src"] for p in ps],
                                      f"{got} of {total(o)}"))
    # 4-5: shipping
    if deliveries is None:
        rep.skipped += ["duplicate_shipping", "failed_delivery_fee"]
    else:
        for oid, dels in dl_by.items():
            seen: dict[tuple, dict] = {}
            for d in dels:
                status = _low(_f(d, "status", "الحالة"))
                fee = money(_f(d, "shipping_fee", "fee", "shipping", "رسوم_الشحن"))
                k = (status, fee, _f(d, "date", "التاريخ"))
                if k in seen and fee > 0:
                    rep.leaks.append(Leak("duplicate_shipping", oid, fee, [seen[k]["_src"], d["_src"]]))
                    continue
                seen[k] = d
                if status in FAILED and fee > 0:
                    rep.leaks.append(Leak("failed_delivery_fee", oid, fee, [d["_src"]]))
    # 6-7: returns
    if returns is None:
        rep.skipped += ["refund_above_order", "refund_no_restock"]
    else:
        for r in returns:
            oid = _f(r, "order_id", "order", "رقم_الطلب")
            refund = money(_f(r, "refund", "refund_amount", "المبلغ_المسترجع"))
            o = od.get(oid)
            if o is not None and refund > total(o):
                rep.leaks.append(Leak("refund_above_order", oid, refund - total(o), [o["_src"], r["_src"]]))
            if refund > 0 and _low(_f(r, "restocked", "back_in_stock", "رجع_للمخزون")) in NO:
                cost = money(_f(r, "item_cost", "cost", "التكلفة"))
                if cost > 0:
                    rep.leaks.append(Leak("refund_no_restock", oid, cost, [r["_src"]]))
    order = {k: i for i, k in enumerate(KINDS)}
    rep.leaks.sort(key=lambda x: (order[x.kind], x.order_id))
    return rep


def _amt(d: Decimal, cur: str) -> str:
    s = f"{d:,.2f}".rstrip("0").rstrip(".") if d != d.to_integral() else f"{d:,.0f}"
    return f"{s} {cur}".strip()


def render(rep: LeakReport, lang: str = "ar", *, max_lines: int = 40) -> str:
    cur = rep.currency
    if lang != "ar":
        head = f"Cash leak: {_amt(rep.total(), cur)} lost across {len(rep.leaks)} findings in {rep.orders} orders."
    else:
        head = f"التسرب النقدي: {_amt(rep.total(), cur)} ضايعين، {len(rep.leaks)} بند من {rep.orders} طلب."
    out = [head, ""]
    for k, (n, amt) in rep.by_kind().items():
        out.append(f"- {LABEL_AR[k] if lang == 'ar' else k}: {n} — {_amt(amt, cur)}")
    if rep.skipped:
        out.append("")
        out.append(("ما انفحص لأنه ملفه مش موجود: " if lang == "ar" else "Not checked (file missing): ")
                   + "، ".join(LABEL_AR[k] if lang == "ar" else k for k in rep.skipped))
    out += ["", "البنود وسطر بياناتها:" if lang == "ar" else "Findings and their data lines:"]
    for x in rep.leaks[:max_lines]:
        out.append(f"- {x.order_id}: {_amt(x.amount, cur)} ({LABEL_AR[x.kind] if lang == 'ar' else x.kind}) — "
                   + "، ".join(x.sources))
    if len(rep.leaks) > max_lines:
        out.append(f"… و{len(rep.leaks) - max_lines} بند كمان بملف التقرير." if lang == "ar"
                   else f"… and {len(rep.leaks) - max_lines} more in the report file.")
    return "\n".join(out)


def rows(rep: LeakReport) -> list[dict]:
    """The report as table rows (for tables.write_table)."""
    return [{"kind": x.kind, "label": LABEL_AR[x.kind], "order_id": x.order_id, "amount": x.amount,
             "sources": " | ".join(x.sources), "note": x.note} for x in rep.leaks]
