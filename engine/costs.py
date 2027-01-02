"""What a short shipment costs, from plain tables.

Nothing here opens a database or a file. scripts/rebuild_from_platform.py hands
over the demo's tables, client_mode.py hands over a client's, and both get the
same arithmetic.

An order line is a dict:

    order_id, partner, item, ship_date ("YYYY-MM-DD"), units_ordered,
    units_shipped, unit_price, unit_cost, unit_margin, case_size

A value the caller does not have is None or left out. It is never guessed. A
line the caller can't settle carries lacks=(need, ...) and is not priced. A
cost that can't be worked out comes back with status "unpriced" and total_cost
None, so nothing downstream can add it up as a zero.
"""
from __future__ import annotations

from collections import defaultdict
from math import fsum

FORGONE, FINES, CHARGEBACKS, DEDUCTIONS = COSTS = (
    "forgone_revenue", "compliance_fines", "chargebacks", "deductions")
SHORT_SHIP = frozenset({"short_ship"})
NO_ITEM = "UNATTRIBUTED"
BUFFER_TARGETS = (0.95, 0.97, 0.98, 0.99)

# What is missing, and where a business usually finds it.
SOURCES = {
    "orders": ("orders and shipments", "the order export and the shipment file"),
    "repeats": ("an answer on order lines listed more than once", "the order export"),
    "order_id": ("the order number on each line", "the shipment file or the order export"),
    "units_ordered": ("units ordered", "the order export"),
    "units_shipped": ("units shipped", "the shipment file"),
    "unit_price": ("the price on each line", "the price list or the order export"),
    "unit_margin": ("unit margin or unit cost", "your cost file"),
    "unit_cost": ("unit cost", "your cost file"),
    "case_size": ("units in a case", "the item master"),
    "terms": ("the retailer's fine terms", "the retailer's routing or compliance guide"),
    "chargebacks": ("the chargeback list with reasons", "the retailer portal or accounts receivable"),
    "deductions": ("the deduction list with reasons", "remittance advices or accounts receivable"),
    "amount": ("the amount on every row", "the file the row came from"),
    "reason": ("a reason on every row", "the retailer portal or the remittance advice"),
    "reasons": ("which reason codes mean shipped short", "your deductions team or the retailer's code list"),
}

# How a retailer works out a fine, and what each way needs besides units and price.
FINE_NEEDS = {
    "short_cases_wholesale": ("case_size",),
    "flat": ("order_id",),
    "po_cogs": ("order_id", "unit_cost"),
    "shorted_value": ("order_id",),
}


# ---------------------------------------------------------------------------
# What could not be priced
# ---------------------------------------------------------------------------

def gap(need: str, partner: str | None = None) -> dict:
    """One thing that is missing. partner None means it is missing for everyone."""
    missing, source = SOURCES[need]
    return {"need": need, "partner": partner, "missing": missing, "source": source}


def _lacks(line: dict, needs) -> list[str]:
    if line.get("lacks"):
        return list(line["lacks"])
    return [n for n in needs if line.get(n) is None or (n == "case_size" and line[n] <= 0)]


class _Gaps:
    """Gaps in the order they were met, each once."""

    def __init__(self):
        self.found: dict[tuple, dict] = {}

    def add(self, needs, partner):
        for n in needs:
            self.found.setdefault((n, partner), gap(n, partner))

    def list(self) -> list[dict]:
        return list(self.found.values())


def unpriced(dimension: str, gaps: list[dict]) -> dict:
    return {**_rollup(dimension, []), "total_cost": None, "status": "unpriced", "gaps": gaps}


def _priced(dimension: str, rows: list[dict], gaps: list[dict]) -> dict:
    return {**_rollup(dimension, rows), "status": "partly" if gaps else "priced", "gaps": gaps}


def _rollup(dimension: str, rows: list[dict]) -> dict:
    by_retailer = defaultdict(float)
    by_sku = defaultdict(float)
    by_month = defaultdict(float)
    by_retailer_month = defaultdict(float)
    by_sku_month = defaultdict(float)
    by_sku_retailer = defaultdict(float)
    total = 0.0

    for r in rows:
        cost, retailer, sku, month = r["cost"], r["retailer"], r["sku"], r["month"]
        total += cost
        by_retailer[retailer] += cost
        by_sku[sku] += cost
        by_sku_retailer[(sku, retailer)] += cost
        if month:
            by_month[month] += cost
            by_retailer_month[(retailer, month)] += cost
            by_sku_month[(sku, month)] += cost

    return {
        "dimension": dimension,
        "total_cost": total,
        "rows": rows,
        "by_retailer": [{"retailer": k, "cost": v} for k, v in sorted(by_retailer.items())],
        "by_sku": [{"sku": k, "cost": v} for k, v in sorted(by_sku.items(), key=lambda x: -x[1])],
        "by_month": [{"month": k, "cost": v} for k, v in sorted(by_month.items())],
        "by_retailer_month": [
            {"retailer": r, "month": m, "cost": v}
            for (r, m), v in sorted(by_retailer_month.items())
        ],
        "by_sku_month": [
            {"sku": s, "month": m, "cost": v}
            for (s, m), v in sorted(by_sku_month.items())
        ],
        "by_sku_retailer": [
            {"sku": s, "retailer": r, "cost": v}
            for (s, r), v in sorted(by_sku_retailer.items())
        ],
    }


# ---------------------------------------------------------------------------
# Units, sales and fill
# ---------------------------------------------------------------------------

def _short(line: dict):
    """Units short. More shipped than ordered is no shortfall, never a negative one."""
    return max(line["units_ordered"] - line["units_shipped"], 0)


def _month(line: dict) -> str | None:
    day = line.get("ship_date")
    return day[:7] if day else None


def units(lines: list[dict]) -> dict:
    """Units ordered, shipped and short, on the lines that say both. left_out counts the rest."""
    every = len(lines)
    lines = [L for L in lines if not _lacks(L, ("units_ordered", "units_shipped"))]
    ordered = fsum(L["units_ordered"] for L in lines)
    shipped = fsum(L["units_shipped"] for L in lines)
    return {"ordered": ordered, "shipped": shipped, "short": fsum(_short(L) for L in lines),
            "left_out": every - len(lines),
            "fill": shipped / ordered if ordered else 1.0}


def sales(lines: list[dict]) -> dict:
    """Ordered and shipped value, and the fill rate by value."""
    demand = fsum(L["units_ordered"] * L["unit_price"] for L in lines)
    shipped = fsum(L["units_shipped"] * L["unit_price"] for L in lines)
    return {"demand": demand, "shipped": shipped, "fill": shipped / demand if demand else 0,
            "orders": len({L["order_id"] for L in lines}), "lines": len(lines)}


def order_values(lines: list[dict]) -> list[tuple]:
    """What each item is worth on its order: [(order_id, item, ordered value)].

    An order with any item of unknown value is left out whole, so nothing is
    shared over only the items that happen to have a price.
    """
    needs = ("order_id", "units_ordered", "unit_price")
    unknown = {L.get("order_id") for L in lines if _lacks(L, needs)}
    return [(L["order_id"], L["item"], L["units_ordered"] * L["unit_price"]) for L in lines
            if L.get("order_id") not in unknown]


def sales_by_month(lines: list[dict]) -> dict[str, dict]:
    by_month = defaultdict(list)
    for L in lines:
        by_month[_month(L)].append(L)
    return {m: sales(group) for m, group in sorted(by_month.items())}


# ---------------------------------------------------------------------------
# The four costs
# ---------------------------------------------------------------------------

def _cents(value: float) -> float:
    return round(value * 100) / 100


def forgone_sales(lines: list[dict], *, basis: str = "revenue", round_lines: bool = False) -> dict:
    """Units not shipped, at the wholesale price or at the unit margin.

    round_lines rounds each line to the cent before adding, as the client report
    always has. The demo adds first.
    """
    if not lines:
        return unpriced(FORGONE, [gap("orders")])
    gaps, rows, priced = _Gaps(), [], False
    for L in lines:
        lacking = _lacks(L, ("units_ordered", "units_shipped"))
        value = L.get("unit_price")
        if basis == "margin":
            value = L.get("unit_margin")
            if value is None and not _lacks(L, ("unit_price", "unit_cost")):
                value = L["unit_price"] - L["unit_cost"]
        if value is None and not L.get("lacks"):
            lacking.append("unit_margin" if basis == "margin" else "unit_price")
        if lacking:
            gaps.add(lacking, L["partner"])
            continue
        priced = True
        if _short(L) > 0:
            cost = _short(L) * value
            rows.append({"retailer": L["partner"], "sku": L["item"], "month": _month(L),
                         "cost": _cents(cost) if round_lines else cost})
    return _priced(FORGONE, rows, gaps.list()) if priced else unpriced(FORGONE, gaps.list())


def _order_fine(terms: tuple, lines: list[dict]) -> list[tuple[str, float]]:
    """What one order is fined, spread over its items: [(item, dollars)]."""
    kind, rate, target = terms
    ordered = [L["units_ordered"] * L["unit_price"] for L in lines]
    short = [_short(L) * L["unit_price"] for L in lines]
    order_value = sum(ordered)
    shipped_value = sum((L["units_ordered"] - _short(L)) * L["unit_price"] for L in lines)
    short_value = order_value - shipped_value
    fill = shipped_value / order_value if order_value else 1.0

    if kind == "short_cases_wholesale":
        # Short units rounded up to whole cases, capped at the units ordered.
        out = []
        for L in lines:
            fined = min(-(-_short(L) // L["case_size"]) * L["case_size"], L["units_ordered"])
            if fined > 0:
                out.append((L["item"], rate * fined * L["unit_price"]))
        return out
    if kind == "flat":
        if shipped_value >= order_value:
            return []
        return [(max(zip(short, lines), key=lambda x: x[0])[1]["item"], rate)]
    if kind == "po_cogs":
        if fill >= target or order_value <= 0:
            return []
        fine = rate * sum(L["units_ordered"] * L["unit_cost"] for L in lines)
        return [(L["item"], fine * (v / order_value)) for L, v in zip(lines, ordered)]
    if kind == "shorted_value":
        if fill >= target or short_value <= 0:
            return []
        fine = rate * short_value
        return [(L["item"], fine * (v / short_value)) for L, v in zip(lines, short) if v > 0]
    raise ValueError(f"unknown way of working out a fine: {kind!r} (know {sorted(FINE_NEEDS)})")


def compliance_fines(lines: list[dict], terms: dict[str, tuple] | None) -> dict:
    """Fines for shipping short, on each retailer's own terms.

    terms: {partner: (how it is worked out, rate, fill target)}. A partner that
    was shorted and has no terms is a gap. It does not read as no fine.
    """
    if terms is None or not lines:
        return unpriced(FINES, [gap(n) for n, absent in (("orders", not lines), ("terms", terms is None)) if absent])
    orders = defaultdict(list)
    for i, L in enumerate(lines):
        # Without an order number each line stands alone, which is enough for a fine by the case.
        orders[(L["partner"], L["order_id"]) if L.get("order_id") else i].append(L)

    gaps, rows, priced = _Gaps(), [], False
    for group in orders.values():
        partner = group[0]["partner"]
        lacking = {n for L in group for n in _lacks(L, ("units_ordered", "units_shipped", "unit_price"))}
        if partner not in terms:
            if lacking or any(_short(L) for L in group):
                gaps.add(("terms",), partner)
            continue
        kind = terms[partner][0]
        lacking |= {n for L in group for n in _lacks(L, FINE_NEEDS.get(kind, ()))}
        if lacking:
            gaps.add(sorted(lacking), partner)
            continue
        priced = True
        month = _month(group[-1])
        rows += [{"retailer": partner, "sku": item, "month": month, "cost": cost}
                 for item, cost in _order_fine(terms[partner], group)]
    if not priced and gaps.found:
        return unpriced(FINES, gaps.list())
    return _priced(FINES, rows, gaps.list())


def chargebacks(rows: list[dict] | None, reasons=SHORT_SHIP) -> dict:
    """Chargebacks taken for shipping short. Rows: partner, item, month, reason, amount."""
    return _taken(CHARGEBACKS, rows, reasons, {})


def deductions(rows: list[dict] | None, order_values: list[tuple] = (), reasons=SHORT_SHIP) -> dict:
    """Deductions taken for shipping short. Rows: partner, order_id, item, month, reason, amount.

    A deduction is usually against an order, so it is shared over the order's
    items by value. order_values: [(order_id, item, value)].
    """
    lines = defaultdict(list)
    for order_id, item, value in order_values:
        lines[order_id].append((item, value))
    shares = {}
    for order_id, items in lines.items():
        total = sum(v for _, v in items)
        shares[order_id] = [(i, v / total if total > 0 else 1.0 / len(items)) for i, v in items]
    return _taken(DEDUCTIONS, rows, reasons, shares)


def _taken(dimension: str, table: list[dict] | None, reasons, shares: dict) -> dict:
    """Actual amounts from a list. No list is a gap; a list with none for short-ship is a counted zero."""
    if table is None:
        return unpriced(dimension, [gap(dimension)])
    gaps, rows, counted = _Gaps(), [], 0
    for r in table:
        if not r["reason"]:
            gaps.add(("reason",), r["partner"])
            continue
        if r["reason"] not in reasons:
            continue
        counted += 1
        if r["amount"] is None:
            gaps.add(("amount",), r["partner"])
            continue
        split = [(r["item"], 1.0)] if r.get("item") else shares.get(r.get("order_id"), [(NO_ITEM, 1.0)])
        rows += [{"retailer": r["partner"], "sku": item, "month": r["month"], "cost": r["amount"] * share}
                 for item, share in split]
    result = _priced(dimension, rows, gaps.list()) if rows or not gaps.found else unpriced(dimension, gaps.list())
    return {**result, "rows_read": len(table), "rows_counted": counted}


# ---------------------------------------------------------------------------
# Reading the results
# ---------------------------------------------------------------------------

def total(results: dict[str, dict]) -> dict:
    """The sum of what could be priced, and what it leaves out."""
    by_status = {s: [d for d, r in results.items() if r["status"] == s] for s in ("priced", "partly", "unpriced")}
    return {"amount": fsum(r["total_cost"] for r in results.values() if r["status"] != "unpriced"), **by_status}


def cost_for(result: dict, partner: str) -> float | None:
    """One partner's share of one cost; None when it could not be priced for them."""
    found = {r["retailer"]: r["cost"] for r in result["by_retailer"]}
    if result["status"] == "unpriced":
        return None
    if partner not in found and partner in {g["partner"] for g in result["gaps"]}:
        return None
    return found.get(partner, 0.0)


def partly_for(result: dict, partner: str) -> bool:
    """True when a partner's figure leaves something out."""
    return cost_for(result, partner) is not None and partner in {g["partner"] for g in result["gaps"]}


def by_item(results: dict[str, dict]) -> list[tuple[str, float]]:
    """Every priced dollar by item, largest first."""
    out = defaultdict(float)
    for result in results.values():
        for r in result["by_sku"]:
            out[r["sku"]] += r["cost"]
    return sorted(out.items(), key=lambda x: -x[1])


def detail(results: dict[str, dict]) -> list[dict]:
    """Every priced dollar by cost, partner, item and month."""
    out = defaultdict(float)
    for dimension, result in results.items():
        for r in result["rows"]:
            out[(dimension, r["retailer"], r["sku"], r["month"])] += r["cost"]
    return [{"dimension": d, "partner": p, "item": i, "month": m, "cost": v} for (d, p, i, m), v in out.items()]


# ---------------------------------------------------------------------------
# What if fill were higher
# ---------------------------------------------------------------------------

def simulate_buffer(lines: list[dict], results: dict[str, dict], terms: dict, current_fill: float,
                    fined_lines: list[dict] | None = None) -> list[dict]:
    """The four costs with every line lifted to at least each target fill.

    Forgone sales and fines are worked out again on the lifted lines.
    Chargebacks and deductions are events that happened, so they are scaled by
    the share of the shortfall that would remain. Every cost must be priced.
    fined_lines: the lines fines are worked out on, when that is not all of
    them (a partner whose actual fines are in the chargebacks is not modeled too).
    """
    def lift(rows, target):
        return [{**L, "units_shipped": min(L["units_ordered"], max(L["units_shipped"], round(L["units_ordered"] * target)))}
                for L in rows]

    scenarios = []
    for target in BUFFER_TARGETS:
        left = max(0.0, min(1.0, (1.0 - target) / (1.0 - current_fill))) if current_fill < 1.0 else 0.0
        after = {
            FORGONE: forgone_sales(lift(lines, target))["total_cost"],
            FINES: compliance_fines(lift(lines if fined_lines is None else fined_lines, target), terms)["total_cost"],
            CHARGEBACKS: results[CHARGEBACKS]["total_cost"] * left,
            DEDUCTIONS: results[DEDUCTIONS]["total_cost"] * left,
        }
        before = {d: results[d]["total_cost"] for d in COSTS}
        saved = sum(before.values()) - sum(after.values())
        scenarios.append({
            "target_fill_rate": target,
            "actual_fill_rate_achieved": target,
            "total_cost": sum(after.values()),
            "total_recovery": saved,
            "recovery_pct": saved / sum(before.values()) * 100 if sum(before.values()) else 0,
            "by_dimension": {
                d: {
                    "original": before[d],
                    "simulated": after[d],
                    "recovery": before[d] - after[d],
                    "recovery_pct": (before[d] - after[d]) / before[d] * 100 if before[d] else 0,
                }
                for d in COSTS
            },
        })
    return scenarios
