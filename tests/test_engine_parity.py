"""The demo script's output on made-up orders, held to what it was before the
calculations moved into engine/.

expected_small.json was written by the script as it stood on main at 56ed9de.
The whole script runs, queries included, against an in-memory stand-in for the
platform's tables; nothing connects to a database server.

    python tests/test_engine_parity.py OUT.json    # write the current output
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"
EXPECTED = FIXTURES / "expected_small.json"


class _Cursor(sqlite3.Cursor):
    """Enough of a psycopg2 cursor for the script's queries."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def execute(self, sql, *args):
        sql = re.sub(r"to_char\((\S+), 'YYYY-MM'\)", r"strftime('%Y-%m', \1)", sql)
        return super().execute(re.sub(r"::(float|text)", "", sql), *args)


class _Connection(sqlite3.Connection):
    def cursor(self, cursor_factory=None):
        return super().cursor(_Cursor)


def platform(data: dict) -> sqlite3.Connection:
    """The made-up orders, laid out as the platform's raw tables."""
    conn = sqlite3.connect(":memory:", factory=_Connection)
    conn.row_factory = sqlite3.Row
    conn.create_function("LEAST", -1, lambda *v: min((x for x in v if x is not None), default=None), deterministic=True)  # Postgres skips nulls
    conn.execute("ATTACH ':memory:' AS raw")
    conn.executescript("""
        CREATE TABLE raw.product_master (sku, product_name, product_line, case_pack_qty);
        CREATE TABLE raw.sku_costs (sku, cogs_per_unit);
    """)
    for kind in ("retailer", "distributor"):
        conn.executescript(f"""
            CREATE TABLE raw.{kind}_orders (order_id, {kind}_id);
            CREATE TABLE raw.{kind}_order_lines (order_id, sku, units_ordered, units_current, unit_price, line_total);
            CREATE TABLE raw.{kind}_shipments (shipment_id, order_id, ship_date);
            CREATE TABLE raw.{kind}_shipment_lines (shipment_id, sku, units_ordered, units_shipped);
            CREATE TABLE raw.{kind}_chargebacks (month, {kind}_id, reason, sku, amount);
            CREATE TABLE raw.{kind}_deductions (deduction_id, {kind}_id, order_id, deduction_type, amount, deduction_date);
        """)

    def add(table, *values):
        conn.execute(f"INSERT INTO raw.{table} VALUES ({','.join('?' * len(values))})", values)

    def kind(partner):
        return "retailer" if partner.startswith("RET-") else "distributor"

    for p in data["products"]:
        add("product_master", p["sku"], p["product_name"], p["product_line"], p["case_pack_qty"])
        add("sku_costs", p["sku"], p["cogs_per_unit"])
    for partner, order, day, lines in data["orders"]:
        k = kind(partner)
        add(f"{k}_orders", order, partner)
        add(f"{k}_shipments", f"S-{order}", order, day)
        for sku, ordered, shipped, price in lines:
            add(f"{k}_order_lines", order, sku, ordered, ordered, price, round(ordered * price, 2))
            add(f"{k}_shipment_lines", f"S-{order}", sku, ordered, shipped)
    for partner, month, reason, sku, amount in data["chargebacks"]:
        add(f"{kind(partner)}_chargebacks", month, partner, reason, sku, amount)
    for i, (partner, order, day, why, amount) in enumerate(data["deductions"]):
        add(f"{kind(partner)}_deductions", i, partner, order, why, amount, day)
    return conn


def run_script(data: dict, out: Path) -> dict:
    """Run the demo script end to end and return its eight files."""
    with pytest.MonkeyPatch.context() as mp:
        # The module refuses to import without DATABASE_URL; this one is never used.
        mp.setenv("DATABASE_URL", "postgresql://unused.invalid/none")
        mp.syspath_prepend(str(ROOT / "scripts"))
        import rebuild_from_platform as script
        mp.setattr(script, "REPO", out)
        mp.setattr(script, "JSON_DIR", out / "json")
        mp.setattr(script, "COST_DB", out / "cost.db")
        mp.setattr(script, "pg_connect", lambda: platform(data))
        # The orders here carry the old chargeback name, and fines and the model side by side: the
        # arithmetic is what is held still. tests/test_platform_fines.py holds which partner gets which.
        mp.setattr(script, "SHORT_LOAD_FINES", frozenset({"short_ship"}))
        mp.setattr(script, "modeled_terms", lambda charged: dict(script.FINE_SCHEDULE))
        assert script.main() == 0
    files = {p.name: json.loads(p.read_text(encoding="utf-8")) for p in sorted((out / "json").iterdir())}
    del files["meta.json"]["last_updated"]
    return files


def small_orders() -> dict:
    return json.loads((FIXTURES / "orders_small.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def actual(tmp_path_factory):
    return run_script(small_orders(), tmp_path_factory.mktemp("demo"))


def test_the_script_writes_the_same_eight_files(actual):
    assert sorted(actual) == sorted(json.loads(EXPECTED.read_text(encoding="utf-8")))


@pytest.mark.parametrize("name", ["buffer_scenarios", "cost_by_month", "cost_by_retailer", "cost_by_sku",
                                  "cost_summary", "meta", "orders_by_month", "validation"])
def test_output_is_what_it_was_before_the_move(actual, name):
    expected = json.loads(EXPECTED.read_text(encoding="utf-8"))
    assert actual[f"{name}.json"] == expected[f"{name}.json"]


def _cost(files, dimension, retailer, month):
    return sum(r["cost"] for r in files["cost_by_retailer.json"]
               if (r["dimension"], r["retailer"], r["month"]) == (dimension, retailer, month))


def test_the_orders_reach_every_partner_and_every_cost(actual):
    assert len({r["retailer"] for r in actual["cost_by_retailer.json"]}) == 9
    assert all(r["total_cost"] > 0 for r in actual["cost_summary.json"])


def test_an_order_filled_in_full_costs_nothing(actual):
    assert _cost(actual, "forgone_revenue", "Costco", "2025-03") == 0      # RO-4
    assert _cost(actual, "compliance_fines", "Costco", "2025-03") == 0


def test_rounding_up_to_a_case_is_capped_at_the_units_ordered(actual):
    # RO-2: 15 short of 20 in cases of 12 rounds up to 24, capped at 20; 39 short
    # of 240 in cases of 24 rounds up to 48.
    assert _cost(actual, "compliance_fines", "Walmart", "2025-02") == pytest.approx(
        0.03 * (20 * 3.78 + 48 * 4.40), abs=0.01)


def test_an_order_exactly_at_the_target_is_not_fined(actual):
    assert _cost(actual, "forgone_revenue", "Whole Foods", "2025-01") > 0  # RO-5, 95 of 100
    assert _cost(actual, "compliance_fines", "Whole Foods", "2025-01") == 0
    assert _cost(actual, "compliance_fines", "Whole Foods", "2025-02") > 0  # RO-6, below it


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUTF8", "1")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        files = run_script(small_orders(), Path(tmp))
    Path(sys.argv[1]).write_text(json.dumps(files, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
