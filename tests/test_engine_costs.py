"""The four costs, on hand-worked orders. No database driver needed."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from engine import costs  # noqa: E402


def line(partner="Acme Grocers", order="O-1", item="A", ordered=100, shipped=90, price=4.0, cost=2.5, case=12,
         day="2026-03-14", **more):
    return {"partner": partner, "order_id": order, "item": item, "units_ordered": ordered, "units_shipped": shipped,
            "unit_price": price, "unit_cost": cost, "case_size": case, "ship_date": day, **more}


def price_all(lines, terms=None, chargebacks=None, deductions=None):
    return {costs.FORGONE: costs.forgone_sales(lines), costs.FINES: costs.compliance_fines(lines, terms),
            costs.CHARGEBACKS: costs.chargebacks(chargebacks), costs.DEDUCTIONS: costs.deductions(deductions)}


# Two items short on one order: 10 of 100 at $4.00 and 20 of 50 at $6.00.
# Ordered $700, shipped $540, short $160, fill 77.1%. Cost of goods $250 + $150.
ORDER = [line(), line(item="B", ordered=50, shipped=30, price=6.0, cost=3.0, case=8)]


@pytest.mark.parametrize("terms, by_item", [
    # 10 short is one case of 12, 20 short is three cases of 8: 3% of 12 x $4 and 24 x $6.
    (("short_cases_wholesale", 0.03, 0.0), {"A": 1.44, "B": 4.32}),
    # One fee an order, on the item with the most value short.
    (("flat", 250.0, 0.0), {"B": 250.0}),
    # 2% of the order's $400 cost of goods, shared by ordered value, 400:300.
    (("po_cogs", 0.02, 0.95), {"A": 8 * 4 / 7, "B": 8 * 3 / 7}),
    # 3% of the $160 short, shared by value short, 40:120.
    (("shorted_value", 0.03, 0.95), {"A": 1.2, "B": 3.6}),
])
def test_each_way_of_working_out_a_fine(terms, by_item):
    result = costs.compliance_fines(ORDER, {"Acme Grocers": terms})
    assert result["status"] == "priced"
    assert {r["sku"]: r["cost"] for r in result["by_sku"]} == pytest.approx(by_item)
    assert result["total_cost"] == pytest.approx(sum(by_item.values()))


def test_unknown_fine_terms_are_an_error():
    with pytest.raises(ValueError, match="made_up"):
        costs.compliance_fines(ORDER, {"Acme Grocers": ("made_up", 1.0, 0.0)})


def test_no_fine_terms_leaves_fines_unpriced_and_the_total_incomplete():
    results = price_all(ORDER, terms=None, chargebacks=[], deductions=[])
    fines = results[costs.FINES]
    assert fines["status"] == "unpriced" and fines["total_cost"] is None
    assert "routing or compliance guide" in fines["gaps"][0]["source"]
    total = costs.total(results)
    assert total["amount"] == pytest.approx(160.0)
    assert total["unpriced"] == [costs.FINES]
    assert len(total["priced"]) == 3


def test_an_unpriced_cost_cannot_be_added_up_by_accident():
    with pytest.raises(TypeError):
        sum(r["total_cost"] for r in price_all(ORDER).values())


def test_a_list_with_no_short_ship_rows_is_a_counted_zero():
    rows = [{"partner": "Acme Grocers", "month": "2026-04", "reason": "promo", "amount": 90.0}]
    result = costs.deductions(rows)
    assert (result["status"], result["total_cost"]) == ("priced", 0.0)
    assert (result["rows_read"], result["rows_counted"]) == (1, 0)
    assert costs.cost_for(result, "Acme Grocers") == 0.0


def test_terms_for_two_of_three_retailers_is_partly_priced():
    lines = [line(partner=p, order=p) for p in ("One", "Two", "Three")]
    flat = ("flat", 50.0, 0.0)
    results = price_all(lines, terms={"One": flat, "Two": flat})
    fines = results[costs.FINES]
    assert (fines["status"], fines["total_cost"]) == ("partly", 100.0)
    assert [g["partner"] for g in fines["gaps"]] == ["Three"]
    assert costs.cost_for(fines, "Three") is None and costs.cost_for(fines, "One") == 50.0
    total = costs.total(results)
    assert total["partly"] == [costs.FINES] and costs.FINES not in total["priced"]


def test_a_retailer_shipped_in_full_needs_no_terms():
    lines = [line(partner="One"), line(partner="Two", order="O-2", shipped=100)]
    assert costs.compliance_fines(lines, {"One": ("flat", 50.0, 0.0)})["status"] == "priced"


@pytest.mark.parametrize("kind, without, asks_for", [
    ("flat", {"order": None}, "the order number"), ("po_cogs", {"cost": None}, "unit cost"),
    ("short_cases_wholesale", {"case": None}, "units in a case"), ("short_cases_wholesale", {"case": 0}, "units in a case"),
])
def test_a_fine_that_needs_more_than_the_file_has_is_unpriced(kind, without, asks_for):
    result = costs.compliance_fines([line(**without)], {"Acme Grocers": (kind, 0.03, 0.95)})
    assert result["status"] == "unpriced"
    assert asks_for in result["gaps"][0]["missing"]


def test_a_fine_by_the_case_needs_no_order_number():
    result = costs.compliance_fines([line(order=None), line(order=None, item="B")],
                                    {"Acme Grocers": ("short_cases_wholesale", 0.03, 0.0)})
    assert result["total_cost"] == pytest.approx(2 * 0.03 * 12 * 4.0)


def test_two_partners_can_use_the_same_order_number():
    flat = ("flat", 50.0, 0.0)
    result = costs.compliance_fines([line(partner="One"), line(partner="Two")], {"One": flat, "Two": flat})
    assert result["total_cost"] == 100.0


def test_no_margin_or_cost_gives_wholesale_only():
    lines = [line(cost=None)]
    assert costs.forgone_sales(lines)["total_cost"] == 40.0
    margin = costs.forgone_sales(lines, basis="margin")
    assert margin["total_cost"] is None
    assert margin["gaps"][0]["source"] == "your cost file"


def test_margin_comes_from_the_margin_or_the_cost():
    assert costs.forgone_sales([line()], basis="margin")["total_cost"] == pytest.approx(15.0)
    assert costs.forgone_sales([line(cost=None, unit_margin=1.25)], basis="margin")["total_cost"] == pytest.approx(12.5)


def test_more_shipped_than_ordered_is_no_shortfall():
    over = [line(ordered=100, shipped=130), line(item="B", ordered=100, shipped=90)]
    assert costs.units(over)["short"] == 10
    assert costs.forgone_sales(over)["total_cost"] == 40.0
    # The extra units of A do not hide the missing units of B.
    assert costs.compliance_fines(over, {"Acme Grocers": ("shorted_value", 0.03, 0.97)})["total_cost"] == pytest.approx(1.2)


def test_lines_with_no_shipped_units_are_a_gap_for_that_partner_only():
    result = costs.forgone_sales([line(partner="One"), line(partner="Two", shipped=None)])
    assert (result["status"], result["total_cost"]) == ("partly", 40.0)
    assert result["gaps"] == [costs.gap("units_shipped", "Two")]


def test_a_deduction_is_shared_over_its_order_and_kept_when_there_is_none():
    rows = [{"partner": "One", "order_id": "O-1", "month": "2026-04", "reason": "short_ship", "amount": 70.0},
            {"partner": "One", "order_id": None, "month": None, "reason": "short_ship", "amount": 5.0},
            {"partner": "One", "order_id": "O-1", "item": "B", "month": "2026-04", "reason": "short_ship", "amount": 1.0}]
    result = costs.deductions(rows, [("O-1", "A", 400.0), ("O-1", "B", 300.0)])
    assert {r["sku"]: r["cost"] for r in result["by_sku"]} == pytest.approx({"A": 40.0, "B": 31.0, costs.NO_ITEM: 5.0})
    assert result["total_cost"] == pytest.approx(76.0)
    assert sum(r["cost"] for r in costs.detail({costs.DEDUCTIONS: result})) == pytest.approx(76.0)


def test_each_line_can_be_rounded_to_the_cent_before_adding():
    lines = [line(ordered=1, shipped=0, price=0.335) for _ in range(3)]
    assert costs.forgone_sales(lines)["total_cost"] == pytest.approx(1.005)
    assert costs.forgone_sales(lines, round_lines=True)["total_cost"] == pytest.approx(3 * round(33.5) / 100)
