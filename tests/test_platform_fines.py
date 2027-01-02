"""The platform's own fines for a short load are read, and never counted beside a modeled one.

Nothing here connects to a database.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def rebuild(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody@localhost:1/none")
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    monkeypatch.syspath_prepend(str(ROOT))
    monkeypatch.delitem(sys.modules, "rebuild_from_platform", raising=False)
    import rebuild_from_platform
    return rebuild_from_platform


def _row(partner, reason, amount):
    return {"partner": partner, "item": "CHP-AS-001", "month": "2025-01", "reason": reason, "amount": amount}


def _line(partner, ordered, shipped):
    return {"order_id": partner, "partner": partner, "item": "CHP-AS-001", "ship_date": "2025-01-10",
            "units_ordered": ordered, "units_shipped": shipped, "unit_price": 4.0, "unit_cost": 2.0, "case_size": 12}


CHARGED = [_row("Walmart", "short_case_fine", 12.0), _row("Walmart", "late_delivery", 500.0),
           _row("Kroger", "late_delivery", 500.0), _row("Kroger", "asn_fine", 50.0)]
LINES = [_line("Walmart", 100, 50), _line("Kroger", 100, 50)]


def test_only_the_short_load_fine_counts(rebuild):
    result = rebuild.costs.chargebacks(CHARGED, rebuild.SHORT_LOAD_FINES)
    assert result["total_cost"] == 12.0 and result["rows_counted"] == 1


def test_a_partner_with_its_own_fines_is_not_modeled_too(rebuild):
    terms = rebuild.modeled_terms(CHARGED)
    assert "Walmart" not in terms and "Kroger" in terms
    fines = rebuild.costs.compliance_fines(rebuild.lines_to_model(LINES, terms), terms)
    assert fines["status"] == "priced" and {r["retailer"] for r in fines["by_retailer"]} == {"Kroger"}


def test_the_what_if_leaves_it_out_as_well(rebuild):
    c = rebuild.costs
    terms = rebuild.modeled_terms(CHARGED)
    modeled = rebuild.lines_to_model(LINES, terms)
    results = {c.FORGONE: c.forgone_sales(LINES), c.FINES: c.compliance_fines(modeled, terms),
               c.CHARGEBACKS: c.chargebacks(CHARGED, rebuild.SHORT_LOAD_FINES), c.DEDUCTIONS: c.deductions([])}
    at_95 = c.simulate_buffer(LINES, results, terms, 0.5, fined_lines=modeled)[0]
    only_kroger = c.compliance_fines([_line("Kroger", 100, 95)], terms)["total_cost"]
    assert at_95["by_dimension"][c.FINES]["simulated"] == pytest.approx(only_kroger)


def test_a_partner_with_no_schedule_stops_the_rebuild(rebuild):
    with pytest.raises(SystemExit):
        rebuild.lines_to_model([_line("Somebody New", 10, 5)], rebuild.FINE_SCHEDULE)
