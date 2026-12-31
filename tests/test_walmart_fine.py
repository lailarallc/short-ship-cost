"""Walmart OTIF fine — anchors A5.15 and A5.17.

The engine fines 3% of the wholesale price to Walmart on each short line's
shortfall rounded up to whole cases, every month, with no monthly pass/fail
gate (A5.17, a modeling assumption). The old model fined the whole line's COGS
whenever line fill fell below 98%, and the 2026-09-25 model fined manufacturing
cost on short units; these cases fail under both.

Runs the fine logic on synthetic POs; nothing connects to a database.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from engine import costs  # noqa: E402

TERMS = {"Walmart": ("short_cases_wholesale", 0.03, 0.0), "Costco": ("flat", 250.0, 0.0)}


def _line(order, partner, ordered, shipped, cogs=2.0, price=4.0, case_pack=12, sku="CHP-AS-001", month="2025-01"):
    return {"order_id": order, "partner": partner, "item": sku, "ship_date": f"{month}-10",
            "units_ordered": ordered, "units_shipped": shipped,
            "unit_price": price, "unit_cost": cogs, "case_size": case_pack}


LINES = [
    # A: alone in its PO and month at 99% fill, 1 short unit, fined 1 whole
    # case of 12. A line, PO or month gate at 95% or 98% would not fine it.
    _line("RO-1", "Walmart", 100, 99, month="2025-02"),
    # B: 10 short units in cases of 6, fined 2 cases = 12 units.
    # C: full, not fined.
    _line("RO-3", "Walmart", 96, 86, case_pack=6, sku="CHP-PS-002"),
    _line("RO-3", "Walmart", 48, 48, sku="CHP-HC-003"),
    # D: rounding up to a case of 24 would exceed the 20 ordered; capped at 20.
    _line("RO-4", "Walmart", 20, 15, case_pack=24, sku="CHP-SJ-004", month="2025-03"),
    _line("RO-2", "Costco", 20, 18),
]


def test_walmart_fines_whole_cases_at_wholesale_ungated():
    result = costs.compliance_fines(LINES, TERMS)
    by_retailer = {r["retailer"]: r["cost"] for r in result["by_retailer"]}
    walmart = 0.03 * (12 + 12 + 20) * 4.0
    assert by_retailer["Walmart"] == pytest.approx(walmart)
    assert by_retailer["Costco"] == pytest.approx(250.0)
    assert result["total_cost"] == pytest.approx(walmart + 250.0)


def test_walmart_whatif_fines_only_remaining_short_cases():
    # At a 95% floor: A stays at 99 (1 short -> 12), B lifts to 91 (5 short
    # -> 6), D lifts to 19 (1 short -> 20, capped).
    results = {costs.FORGONE: costs.forgone_sales(LINES), costs.FINES: costs.compliance_fines(LINES, TERMS),
               costs.CHARGEBACKS: costs.chargebacks([]), costs.DEDUCTIONS: costs.deductions([])}
    at_95 = costs.simulate_buffer(LINES, results, TERMS, 0.9)[0]
    assert at_95["target_fill_rate"] == 0.95
    assert at_95["by_dimension"][costs.FINES]["simulated"] == pytest.approx(
        0.03 * (12 + 6 + 20) * 4.0 + 250.0)
