"""A whole client run for Quellwood Provisions, an invented company.

Worked by hand from tests/fixtures/made_up_client/:
  short cases x case price   4 x 39.00 + 12 x 45.00 + 8 x 38.40 + 15 x 42.00 = 1,633.20
  short units                48 + 144 + 96 + 180 = 468 of 3,810 ordered
  SHORTAGE deductions        62.40 + 210.00 + 45.00 = 317.40
Order 70031 has no shipment, so it is a question and not a shortfall.
"""
from __future__ import annotations

import csv
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FILES = ROOT / "tests" / "fixtures" / "made_up_client"
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]
import check_published_data as published  # noqa: E402
import client_mode  # noqa: E402
from engine import costs  # noqa: E402


def _status():
    return subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True, check=True).stdout


@pytest.fixture(scope="module")
def result(tmp_path_factory):
    before = _status()
    res = client_mode.run(str(FILES / "engagement.demo.yml"), None, str(tmp_path_factory.mktemp("quellwood")),
                          orders=str(FILES / "orders.csv"), shipments=str(FILES / "shipments.csv"),
                          deductions=str(FILES / "deductions.csv"))
    assert _status() == before, "the run changed a file in the repo"
    return res


@pytest.fixture(scope="module")
def page(result):
    return Path(result["report"]).read_text(encoding="utf-8")


def test_the_figures_are_the_hand_worked_ones(result):
    assert result["status"] == "ok"
    assert result["total_forgone"] == 1633.20
    assert result["costs"][costs.DEDUCTIONS] == pytest.approx(317.40)
    assert result["total"] == 1950.60
    assert (result["total_shorted_units"], result["fill_rate_pct"]) == (468, 87.72)


def test_the_missing_files_leave_their_costs_unpriced(result, page):
    assert result["unpriced"] == [costs.FINES, costs.CHARGEBACKS]
    assert page.count("Not priced") >= 2
    assert "routing or compliance guide" in page
    assert "the retailer portal or accounts receivable" in page
    assert "Not in this figure: compliance fines and chargebacks." in page


def test_the_order_with_no_shipment_is_a_question(result, page):
    assert result["partly"] == [costs.FORGONE]
    assert any("order 70031, item QP-101" in q for q in result["questions"])
    assert "Did they ship nothing" in page


def test_the_report_uses_the_clients_names_and_none_of_the_demos(page):
    for name in ("Harrow &amp; Vine Markets", "Bellmont Foods", "Tri-County Distribution"):
        assert name in page
    for name in ("Cinderhaven", "Walmart", "UNFI", "52%"):
        assert name not in page


def test_the_csvs_add_up_to_the_report(result):
    rows = list(csv.DictReader(open(result["detail_csv"], encoding="utf-8")))
    assert sum(float(r["amount"]) for r in rows) == pytest.approx(1950.60, abs=0.02)
    assert [r["amount"] for r in rows if (r["item"], r["month"]) == ("Not tied to an item", "Not tied to a month")] == ["45.00"]
    by_retailer = {r["retailer"]: r for r in csv.DictReader(open(result["csv"], encoding="utf-8"))}
    assert by_retailer["Bellmont Foods"]["compliance_fines"] == "not priced"
    assert by_retailer["Bellmont Foods"]["deductions"] == "45.00"
    assert by_retailer["Bellmont Foods"]["part_priced"] == ""
    assert by_retailer["Tri-County Distribution"]["part_priced"] == "forgone_revenue; fill_rate"


def test_a_retailer_with_an_unsettled_order_is_marked_part(page):
    assert "$630 (part)" in page and "85.00% (part)" in page
    assert "order lines left out: 1" in page


def test_these_results_cannot_be_published(result, tmp_path):
    public = tmp_path / "public"
    shutil.copytree(published.PUBLIC, public)
    for key in ("report", "csv", "detail_csv"):
        shutil.copy(result[key], public / "data")
    assert len(published.problems(public)) == 3
