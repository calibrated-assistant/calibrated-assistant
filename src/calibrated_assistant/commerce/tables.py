"""Read and write CSV / Excel tables, and reconcile two tables (batch 2).

Rows are dicts with lower-case, stripped header names. Every row remembers where it came from (`_src` = "file:line"),
so each finding in a report can point at the exact data line."""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

MAX_ROWS = 200_000
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩٫٬", "0123456789.,")


class TableError(ValueError):
    pass


def _key(h: object) -> str:
    return re.sub(r"\s+", "_", str(h or "").strip().lower())


def money(v: object) -> Decimal:
    """'₪1,250.50' / '١٬٢٥٠' / '(30)' / '' -> Decimal. Empty is 0; anything else unreadable raises."""
    if isinstance(v, Decimal):
        return v
    if v is None:
        return Decimal("0")
    if isinstance(v, (int, float)):
        return Decimal(str(v))
    s = str(v).translate(_AR_DIGITS).strip()
    if not s:
        return Decimal("0")
    neg = s.startswith("(") and s.endswith(")")
    s = re.sub(r"[^\d.,\-]", "", s)
    if re.fullmatch(r"-?\d{1,3}(?:,\d{3})+(?:\.\d+)?", s):
        s = s.replace(",", "")
    elif re.fullmatch(r"-?\d+,\d{1,2}", s):
        s = s.replace(",", ".")
    try:
        d = Decimal(s)
    except InvalidOperation:
        raise TableError(f"not a number: {v!r}") from None
    return -d if neg else d


def read_table(path: Path | str, *, sheet: str | None = None) -> list[dict]:
    p = Path(path)
    if not p.is_file():
        raise TableError(f"missing file: {p.name}")
    ext = p.suffix.lower()
    rows: list[dict] = []
    if ext in (".csv", ".tsv", ".txt"):
        raw = p.read_bytes().decode("utf-8-sig", errors="replace")
        dialect = csv.excel_tab if ext == ".tsv" or ("\t" in raw.split("\n", 1)[0] and "," not in raw.split("\n", 1)[0]) \
            else csv.excel
        rd = csv.reader(io.StringIO(raw), dialect)
        header = None
        for i, rec in enumerate(rd, 1):
            if not any(c.strip() for c in rec):
                continue
            if header is None:
                header = [_key(h) for h in rec]
                continue
            row = {header[j]: (rec[j].strip() if j < len(rec) else "") for j in range(len(header))}
            row["_src"] = f"{p.name}:{i}"
            rows.append(row)
            if len(rows) > MAX_ROWS:
                raise TableError("too many rows")
    elif ext in (".xlsx", ".xlsm"):
        try:
            import openpyxl
        except ImportError:
            raise TableError("openpyxl is not installed; save the sheet as CSV") from None
        wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
        ws = wb[sheet] if sheet else wb.worksheets[0]
        header = None
        for i, rec in enumerate(ws.iter_rows(values_only=True), 1):
            if not any(c not in (None, "") for c in rec):
                continue
            if header is None:
                header = [_key(h) for h in rec]
                continue
            row = {header[j]: ("" if j >= len(rec) or rec[j] is None else str(rec[j]).strip()) for j in range(len(header))}
            row["_src"] = f"{p.name}:{i}"
            rows.append(row)
        wb.close()
    else:
        raise TableError(f"unsupported table type: {ext}")
    return rows


def write_table(path: Path | str, rows: list[dict], columns: list[str] | None = None) -> Path:
    """CSV or XLSX by extension. Never overwrites an existing file (a new name is the caller's choice)."""
    p = Path(path)
    if p.exists():
        raise TableError(f"exists, not overwritten: {p.name}")
    cols = columns or [c for c in (rows[0].keys() if rows else []) if not c.startswith("_")]
    if p.suffix.lower() == ".xlsx":
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(cols)
        for r in rows:
            ws.append([_cell(r.get(c, "")) for c in cols])
        wb.save(p)
    else:
        with open(p, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(cols)
            for r in rows:
                w.writerow([str(r.get(c, "")) for c in cols])
    return p


def _cell(v):
    if isinstance(v, Decimal):
        return float(v)
    return v


@dataclass
class Reconciliation:
    matched: int = 0
    only_left: list[dict] = field(default_factory=list)
    only_right: list[dict] = field(default_factory=list)
    differences: list[tuple[str, Decimal, Decimal, str, str]] = field(default_factory=list)   # key, left, right, srcs
    duplicates: list[tuple[str, str]] = field(default_factory=list)

    @property
    def total_difference(self) -> Decimal:
        return sum((b - a for _, a, b, _, _ in self.differences), Decimal("0"))


def reconcile(left: list[dict], right: list[dict], key: str, left_amount: str, right_amount: str | None = None,
              *, tolerance: Decimal = Decimal("0.01")) -> Reconciliation:
    right_amount = right_amount or left_amount
    rec = Reconciliation()

    def index(rows, side):
        out: dict[str, list[dict]] = {}
        for r in rows:
            k = str(r.get(key, "")).strip()
            if not k:
                continue
            out.setdefault(k, []).append(r)
        for k, rs in out.items():
            if len(rs) > 1:
                rec.duplicates.append((k, side + ": " + ", ".join(x["_src"] for x in rs)))
        return out
    li, ri = index(left, "left"), index(right, "right")
    for k, ls in li.items():
        if k not in ri:
            rec.only_left.extend(ls)
            continue
        a = sum((money(r.get(left_amount)) for r in ls), Decimal("0"))
        b = sum((money(r.get(right_amount)) for r in ri[k]), Decimal("0"))
        if abs(a - b) > tolerance:
            rec.differences.append((k, a, b, ls[0]["_src"], ri[k][0]["_src"]))
        else:
            rec.matched += 1
    for k, rs in ri.items():
        if k not in li:
            rec.only_right.extend(rs)
    return rec
