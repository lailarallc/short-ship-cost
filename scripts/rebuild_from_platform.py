"""Rebuild short-ship cost analysis from the cinderhaven-data-platform
causal fulfillment data.

Queries the Postgres that DATABASE_URL names: a local copy on native
PostgreSQL 17, or a flyctl proxy to production.  Hands its order lines,
chargebacks and deductions to engine/costs.py, which prices the 4 dimensions
(forgone_revenue, compliance_fines, chargebacks, deductions), then writes data/short_ship_cost.db, exports JSON for the React app, and
prints the figure summary.

Run from repo root:
    python scripts/rebuild_from_platform.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import psycopg2
import psycopg2.extras

import prod_guard

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from engine import costs  # noqa: E402

COST_DB = REPO / "data" / "short_ship_cost.db"
JSON_DIR = REPO / "web" / "public" / "data"

CONTRIBUTION_MARGIN_PCT = 0.52
TOP_N_SKUS = 20
DOLLAR_PLACES = 2
PCT_PLACES = 4

# DB connection -- set DATABASE_URL in .env (see .env.example).
# We require the full URL rather than assembling one from a password variable:
# interpolating the credential into a connection string inline would reintroduce
# the pattern the gitleaks rule forbids, and would duplicate connection config
# that .env already owns.
def _bootstrap_env() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    for candidate in [REPO / ".env", REPO.parent / ".env"]:
        if candidate.exists():
            load_dotenv(candidate)
            return


_bootstrap_env()

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    raise EnvironmentError(
        "Set DATABASE_URL in .env before running the pipeline (see .env.example)."
    )

CHANNEL_MAP = {
    "RET-WALMART": "Walmart",
    "RET-COSTCO": "Costco",
    "RET-WHOLEFOODS": "Whole Foods",
    "RET-SPROUTS": "Sprouts",
    "RET-KROGER": "Kroger",
    "RET-REGIONAL": "Regional",
    "DIST-UNFI": "UNFI",
    "DIST-KEHE": "KeHE",
    "DIST-DPI": "DPI Northwest",
}

# Walmart: 3% of Cinderhaven's wholesale price to Walmart (A5.15) on each
# short line's shortfall rounded up to whole cases, since Walmart fines whole
# non-compliant cases. Modeling assumption: the fine applies every month with
# no monthly pass/fail gate (registry A5.17), so it has no threshold; 8th &
# Walton describes a monthly goal instead. Walmart also fines late cases; that
# is a lateness cost, not a short-ship cost, and is left to otif-blind-spot.
FINE_SCHEDULE = {
    "Walmart":    ("short_cases_wholesale", 0.03,  0.0),
    "Costco":     ("flat",            250.0, 0.0),
    "Whole Foods":("po_cogs",         0.02,  0.95),
    "Sprouts":    ("po_cogs",         0.01,  0.90),
    "Kroger":     ("po_cogs",         0.01,  0.90),
    "Regional":   ("po_cogs",         0.01,  0.90),
    "UNFI":       ("shorted_value",   0.03,  0.95),
    "KeHE":       ("po_cogs",         0.02,  0.95),
    "DPI Northwest": ("po_cogs",      0.01,  0.90),
}


# The platform books a retailer's or distributor's fine for a short load as
# short_case_fine (since 2026-12-23; short_ship is no longer a chargeback).
# A short line is also short-paid, and that is still a short_ship deduction.
SHORT_LOAD_FINES = frozenset({"short_case_fine"})


def modeled_terms(chargeback_rows: list[dict]) -> dict[str, tuple]:
    """FINE_SCHEDULE less every partner whose own short-load fines are in the chargebacks.

    Actual fines where they exist, modeled only where there are none: a
    partner with both would be counted twice (owner ruling, 2026-12-31).
    """
    fined = {r["partner"] for r in chargeback_rows if r["reason"] in SHORT_LOAD_FINES}
    return {name: terms for name, terms in FINE_SCHEDULE.items() if name not in fined}


def lines_to_model(lines: list[dict], terms: dict[str, tuple]) -> list[dict]:
    """The order lines compliance_fines prices: those of partners still on modeled terms."""
    unknown = {L["partner"] for L in lines} - set(FINE_SCHEDULE)
    if unknown:
        raise SystemExit(f"No fine schedule for {sorted(unknown)}, so nothing was written.")
    return [L for L in lines if L["partner"] in terms]


def pg_connect():
    prod_guard.check(DATABASE_URL)
    return psycopg2.connect(DATABASE_URL)


def ch(partner_id: str) -> str:
    return CHANNEL_MAP.get(partner_id, partner_id)


# ---------------------------------------------------------------------------
# The platform's tables, as the engine takes them
# ---------------------------------------------------------------------------

DESCRIPTIONS = {
    costs.FORGONE: "Units not shipped × wholesale price. Secondary: forgone contribution margin.",
    costs.FINES: "Modeled OTIF fines on real shortfall events, for the partners with "
                 "no actual short-load fines. Rates from industry-standard retailer compliance programs.",
    costs.CHARGEBACKS: "Fines actually charged for short loads (short_case_fine). "
                       "Actual amounts from platform — no fallback rates.",
    costs.DEDUCTIONS: "Event-driven deductions for short_ship type. "
                      "Actual amounts withheld from remittance payments.",
}


def _rows(conn, sql: str) -> list:
    with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        cur.execute(sql)
        return cur.fetchall()


def load_order_lines(conn, kind: str) -> list[dict]:
    """Every shipped order line. kind: retailer or distributor."""
    sql = f"""
        SELECT
            o.order_id,
            o.{kind}_id AS partner_id,
            sl.sku,
            s.ship_date::text AS ship_date,
            ol.units_current AS units_ordered,
            LEAST(sl.units_shipped, ol.units_current) AS units_shipped,  -- units shipped over are never billed
            ol.unit_price,
            sc.cogs_per_unit,
            pm.case_pack_qty
        -- raw.retailer_shipment_lines and raw.retailer_orders, then raw.distributor_shipment_lines and raw.distributor_orders
        FROM raw.{kind}_shipment_lines sl
        JOIN raw.{kind}_shipments s  ON sl.shipment_id = s.shipment_id
        JOIN raw.{kind}_orders o     ON s.order_id = o.order_id
        JOIN raw.{kind}_order_lines ol ON o.order_id = ol.order_id AND sl.sku = ol.sku
        JOIN raw.sku_costs sc          ON sl.sku = sc.sku
        JOIN raw.product_master pm     ON sl.sku = pm.sku
    """
    return [{
        "order_id": r["order_id"],
        "partner": ch(r["partner_id"]),
        "item": r["sku"],
        "ship_date": r["ship_date"],
        "units_ordered": int(r["units_ordered"]),
        "units_shipped": int(r["units_shipped"]),
        "unit_price": float(r["unit_price"]),
        "unit_cost": float(r["cogs_per_unit"]),
        "case_size": int(r["case_pack_qty"]),
    } for r in _rows(conn, sql)]


def load_chargebacks(conn) -> list[dict]:
    sql = """
        SELECT retailer_id AS partner_id, sku, reason,
               to_char(month, 'YYYY-MM') AS month,
               amount::float AS amount
        FROM raw.retailer_chargebacks
        UNION ALL
        SELECT distributor_id AS partner_id, sku, reason,
               to_char(month, 'YYYY-MM') AS month,
               amount::float AS amount
        FROM raw.distributor_chargebacks
    """
    return [{"partner": ch(r["partner_id"]), "item": r["sku"], "month": r["month"],
             "reason": r["reason"], "amount": float(r["amount"])} for r in _rows(conn, sql)]


def load_deductions(conn) -> list[dict]:
    """Deductions are against an order, not an item; the engine shares them out."""
    sql = """
        SELECT retailer_id AS partner_id, order_id, deduction_type AS reason,
               to_char(deduction_date, 'YYYY-MM') AS month,
               amount::float AS amount
        FROM raw.retailer_deductions
        UNION ALL
        SELECT distributor_id AS partner_id, order_id, deduction_type AS reason,
               to_char(deduction_date, 'YYYY-MM') AS month,
               amount::float AS amount
        FROM raw.distributor_deductions
    """
    return [{"partner": ch(r["partner_id"]), "order_id": r["order_id"], "month": r["month"],
             "reason": r["reason"], "amount": float(r["amount"])} for r in _rows(conn, sql)]


def load_order_values(conn) -> list[tuple]:
    sql = """
        SELECT order_id, sku, line_total::float AS lt FROM raw.retailer_order_lines
        UNION ALL
        SELECT order_id, sku, line_total::float AS lt FROM raw.distributor_order_lines
    """
    return [(r["order_id"], r["sku"], r["lt"]) for r in _rows(conn, sql)]


def compute_time_window(conn) -> tuple[str, str]:
    sql = """
        SELECT MIN(d)::text, MAX(d)::text FROM (
            SELECT ship_date AS d FROM raw.retailer_shipments
            UNION ALL
            SELECT ship_date AS d FROM raw.distributor_shipments
        ) t
    """
    with conn.cursor() as cur:
        cur.execute(sql)
        return cur.fetchone()


def revenue_and_fill(retailer: list[dict], distributor: list[dict]) -> dict:
    """The sales and fill figures the exports print, by channel and overall."""
    r, d, both = costs.sales(retailer), costs.sales(distributor), costs.sales(retailer + distributor)
    return {
        "retailer_fill": r["fill"],
        "distributor_fill": d["fill"],
        "overall_fill": both["fill"],
        "total_demand": both["demand"],
        "total_shipped": both["shipped"],
        "total_orders": both["orders"],
        "total_lines": both["lines"],
    }


def orders_by_month_rows(lines: list[dict]) -> list[dict]:
    return [{"month": m, "shipped_revenue": _rd(v["shipped"]), "demand": _rd(v["demand"]),
             "order_count": v["orders"]} for m, v in costs.sales_by_month(lines).items()]


# ---------------------------------------------------------------------------
# Write SQLite cost DB
# ---------------------------------------------------------------------------

def write_cost_db(results: dict, rev_info: dict, scenarios: list[dict], terms: dict) -> None:
    if COST_DB.exists():
        COST_DB.unlink()
    db = sqlite3.connect(COST_DB)
    cur = db.cursor()
    cur.executescript("""
        CREATE TABLE cost_summary (
            dimension              TEXT PRIMARY KEY,
            total_cost             REAL NOT NULL,
            pct_of_shipped_revenue REAL NOT NULL,
            description            TEXT NOT NULL
        );
        CREATE TABLE cost_by_retailer (
            dimension TEXT NOT NULL,
            retailer  TEXT NOT NULL,
            cost      REAL NOT NULL,
            PRIMARY KEY (dimension, retailer)
        );
        CREATE TABLE cost_by_sku (
            dimension TEXT NOT NULL,
            sku       TEXT NOT NULL,
            cost      REAL NOT NULL,
            PRIMARY KEY (dimension, sku)
        );
        CREATE TABLE cost_by_month (
            dimension TEXT NOT NULL,
            month     TEXT NOT NULL,
            cost      REAL NOT NULL,
            PRIMARY KEY (dimension, month)
        );
        CREATE TABLE cost_parameters (
            name        TEXT PRIMARY KEY,
            value       REAL,
            unit        TEXT,
            basis       TEXT,
            level       TEXT,
            description TEXT,
            source      TEXT
        );
        CREATE TABLE buffer_scenarios (
            target_fill_rate          REAL PRIMARY KEY,
            actual_fill_rate_achieved REAL NOT NULL,
            total_cost                REAL NOT NULL,
            total_recovery            REAL NOT NULL,
            recovery_pct              REAL NOT NULL
        );
        CREATE TABLE buffer_scenario_details (
            target_fill_rate REAL NOT NULL,
            dimension        TEXT NOT NULL,
            original_cost    REAL NOT NULL,
            simulated_cost   REAL NOT NULL,
            recovery_amount  REAL NOT NULL,
            recovery_pct     REAL NOT NULL,
            PRIMARY KEY (target_fill_rate, dimension)
        );
    """)

    shipped = rev_info["total_shipped"]
    for dim, res in results.items():
        pct = (res["total_cost"] / shipped * 100) if shipped else 0
        cur.execute(
            "INSERT INTO cost_summary VALUES (?, ?, ?, ?)",
            (dim, res["total_cost"], pct, res["description"]),
        )
        for r in res["by_retailer"]:
            cur.execute(
                "INSERT INTO cost_by_retailer VALUES (?, ?, ?)",
                (dim, r["retailer"], r["cost"]),
            )
        for r in res["by_sku"]:
            cur.execute(
                "INSERT INTO cost_by_sku VALUES (?, ?, ?)",
                (dim, r["sku"], r["cost"]),
            )
        for r in res["by_month"]:
            cur.execute(
                "INSERT INTO cost_by_month VALUES (?, ?, ?)",
                (dim, r["month"], r["cost"]),
            )

    for name, info in terms.items():
        basis_kind, rate, target = info
        cur.execute(
            "INSERT INTO cost_parameters VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f"fine_{name.lower().replace(' ', '_')}",
             rate, "USD" if basis_kind == "flat" else "fraction",
             basis_kind, "case" if basis_kind == "short_cases_wholesale" else "PO",
             f"{name} compliance fine schedule",
             "docs/cost-engine-benchmarks.md"),
        )

    for scen in scenarios:
        cur.execute(
            "INSERT INTO buffer_scenarios VALUES (?, ?, ?, ?, ?)",
            (scen["target_fill_rate"], scen["actual_fill_rate_achieved"],
             scen["total_cost"], scen["total_recovery"], scen["recovery_pct"]),
        )
        for dim, detail in scen["by_dimension"].items():
            cur.execute(
                "INSERT INTO buffer_scenario_details VALUES (?, ?, ?, ?, ?, ?)",
                (scen["target_fill_rate"], dim,
                 detail["original"], detail["simulated"],
                 detail["recovery"], detail["recovery_pct"]),
            )

    db.commit()
    db.close()


# ---------------------------------------------------------------------------
# Print summary
# ---------------------------------------------------------------------------

def print_summary(results: dict, rev_info: dict, scenarios: list[dict], forgone_margin: float) -> None:
    shipped = rev_info["total_shipped"]
    demand = rev_info["total_demand"]
    print()
    print("=" * 72)
    print("  SHORT-SHIP COST REBUILD — PLATFORM CAUSAL DATA")
    print("=" * 72)
    print()
    print(f"  Retailer fill rate:      {rev_info['retailer_fill']*100:.1f}%")
    print(f"  Distributor fill rate:   {rev_info['distributor_fill']*100:.1f}%")
    print(f"  Overall fill rate:       {rev_info['overall_fill']*100:.1f}%")
    print()
    print(f"  Total demand (invoiced): ${demand:>15,.0f}  (${demand/3:,.0f}/yr)")
    print(f"  Total shipped:           ${shipped:>15,.0f}  (${shipped/3:,.0f}/yr)")
    print(f"  Total orders:            {rev_info['total_orders']:>15,}")
    print(f"  Total shipment lines:    {rev_info['total_lines']:>15,}")
    print()

    dims = ["forgone_revenue", "compliance_fines", "chargebacks", "deductions"]
    print(f"  {'#':<3}{'DIMENSION':<22}{'TOTAL COST (3yr)':>18}{'ANNUAL':>14}{'% OF SHIPPED':>14}")
    print("  " + "-" * 68)
    grand = 0.0
    for i, dim in enumerate(dims, 1):
        res = results[dim]
        pct = (res["total_cost"] / shipped * 100) if shipped else 0
        annual = res["total_cost"] / 3
        grand += res["total_cost"]
        print(f"  {i:<3}{dim:<22}${res['total_cost']:>16,.0f}  ${annual:>11,.0f}  {pct:>12.2f}%")
    grand_pct = (grand / shipped * 100) if shipped else 0
    print("  " + "-" * 68)
    print(f"  {'TOTAL':>25}${grand:>16,.0f}  ${grand/3:>11,.0f}  {grand_pct:>12.2f}%")
    print()

    print(f"  Forgone contribution margin (3yr): ${forgone_margin:>12,.0f}")
    print(f"  Forgone contribution margin (ann): ${forgone_margin/3:>12,.0f}")
    print()

    print("  BY CHANNEL:")
    print(f"  {'Channel':<18}", end="")
    for dim in dims:
        print(f"{dim[:16]:>16}", end="")
    print(f"{'TOTAL':>14}")
    print("  " + "-" * 80)
    channels = sorted({r["retailer"] for res in results.values() for r in res["by_retailer"]})
    for ch_name in channels:
        print(f"  {ch_name:<18}", end="")
        row_total = 0.0
        for dim in dims:
            val = sum(r["cost"] for r in results[dim]["by_retailer"] if r["retailer"] == ch_name)
            row_total += val
            print(f"${val:>14,.0f}", end="")
        print(f"  ${row_total:>11,.0f}")
    print()

    # Buffer scenarios
    print("  BUFFER SCENARIOS (what if fill were higher?):")
    print(f"  {'Target':>8}{'Total Cost':>16}{'Recovery $':>14}{'Recovery %':>12}")
    print("  " + "-" * 50)
    print(f"  {'Baseline':>8}  ${grand:>13,.0f}{'—':>14}{'—':>12}")
    for s in scenarios:
        print(f"  {s['target_fill_rate']*100:>7.0f}%  ${s['total_cost']:>13,.0f}"
              f"  ${s['total_recovery']:>11,.0f}  {s['recovery_pct']:>10.1f}%")
    print()
    print(f"  Wrote {COST_DB}")
    print()


# ---------------------------------------------------------------------------
# JSON export for React app
# ---------------------------------------------------------------------------

def _rd(v: float) -> float:
    return round(v, DOLLAR_PLACES)


def _rp(v: float) -> float:
    return round(v, PCT_PLACES)


def _write_json(path: Path, data) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, ensure_ascii=False)
    path.write_text(text, encoding="utf-8")
    return path.stat().st_size


def _build_meta(rev_info: dict, terms: dict, start_date: str, end_date: str, total_skus: int = 50) -> dict:
    params = {}
    for name, info in terms.items():
        basis_kind, rate, threshold = info
        key = f"fine_{name.lower().replace(' ', '_')}"
        params[key] = {
            "value": rate,
            "unit": "USD" if basis_kind == "flat" else "fraction",
            "basis": basis_kind,
            "level": "case" if basis_kind == "short_cases_wholesale" else "PO",
            "description": f"{name} compliance fine schedule",
        }
    return {
        "last_updated": datetime.now(timezone.utc).isoformat(),
        "time_window": {"start": start_date, "end": end_date},
        "total_skus": total_skus,
        "shipped_revenue": _rd(rev_info["total_shipped"]),
        "total_demand": _rd(rev_info["total_demand"]),
        "total_orders": rev_info["total_orders"],
        "total_lines": rev_info["total_lines"],
        "overall_fill_rate": _rp(rev_info["overall_fill"]),
        "retailer_fill_rate": _rp(rev_info["retailer_fill"]),
        "distributor_fill_rate": _rp(rev_info["distributor_fill"]),
        "contribution_margin_pct": CONTRIBUTION_MARGIN_PCT,
        "cost_parameters": params,
    }


def _build_cost_summary(results: dict, shipped: float) -> list[dict]:
    rows = []
    for dim in ("forgone_revenue", "compliance_fines", "chargebacks", "deductions"):
        res = results[dim]
        pct = (res["total_cost"] / shipped) if shipped else 0
        rows.append({
            "dimension": dim,
            "total_cost": _rd(res["total_cost"]),
            "pct_of_shipped": _rp(pct),
            "description": res["description"],
        })
    return rows


def _build_cost_by_month(results: dict) -> list[dict]:
    rows = []
    for dim in ("forgone_revenue", "compliance_fines", "chargebacks", "deductions"):
        for r in results[dim]["by_month"]:
            rows.append({
                "month": r["month"],
                "dimension": dim,
                "cost": _rd(r["cost"]),
            })
    rows.sort(key=lambda x: (x["month"], x["dimension"]))
    return rows


def _build_cost_by_retailer(results: dict) -> list[dict]:
    rows = []
    for dim in ("forgone_revenue", "compliance_fines", "chargebacks", "deductions"):
        for r in results[dim].get("by_retailer_month", []):
            rows.append({
                "retailer": r["retailer"],
                "dimension": dim,
                "month": r["month"],
                "cost": _rd(r["cost"]),
            })
    rows.sort(key=lambda x: (x["retailer"], x["dimension"], x["month"]))
    return rows


def _build_cost_by_sku(results: dict, conn) -> list[dict]:
    sku_dim: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    sku_dim_month: dict[str, dict[str, dict[str, float]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(float))
    )
    sku_retailer: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))

    for dim in ("forgone_revenue", "compliance_fines", "chargebacks", "deductions"):
        res = results[dim]
        for r in res.get("by_sku", []):
            sku_dim[r["sku"]][dim] += r["cost"]
        for r in res.get("by_sku_month", []):
            sku_dim_month[r["sku"]][r["month"]][dim] += r["cost"]
        for r in res.get("by_sku_retailer", []):
            sku_retailer[r["sku"]][r["retailer"]] += r["cost"]

    sku_totals = {sku: sum(d.values()) for sku, d in sku_dim.items()}

    with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        cur.execute("SELECT sku, product_name, product_line FROM raw.product_master")
        pm = {r["sku"]: (r["product_name"], r["product_line"]) for r in cur}

    sorted_skus = sorted(sku_totals.items(), key=lambda kv: -kv[1])
    top = sorted_skus[:TOP_N_SKUS]
    rest = sorted_skus[TOP_N_SKUS:]

    def by_month_rows(month_map):
        return [
            {"month": m, **{d: _rd(c) for d, c in sorted(dims.items())}}
            for m, dims in sorted(month_map.items())
        ]

    rows = []
    for sku, total in top:
        name, line = pm.get(sku, (sku, "Unknown"))
        rows.append({
            "sku": sku,
            "product_name": name,
            "product_line": line,
            "total_cost": _rd(total),
            "by_dimension": {d: _rd(c) for d, c in sorted(sku_dim[sku].items())},
            "by_retailer": {r: _rd(c) for r, c in sorted(sku_retailer[sku].items())},
            "by_month": by_month_rows(sku_dim_month[sku]),
        })

    if rest:
        other_total = sum(t for _, t in rest)
        other_by_dim: dict[str, float] = defaultdict(float)
        other_by_retailer: dict[str, float] = defaultdict(float)
        other_by_month: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        for sku, _ in rest:
            for d, c in sku_dim[sku].items():
                other_by_dim[d] += c
            for r, c in sku_retailer[sku].items():
                other_by_retailer[r] += c
            for month, dim_costs in sku_dim_month[sku].items():
                for d, c in dim_costs.items():
                    other_by_month[month][d] += c
        rows.append({
            "sku": "Other",
            "product_name": f"Other ({len(rest)} SKUs)",
            "product_line": "Other",
            "total_cost": _rd(other_total),
            "by_dimension": {d: _rd(c) for d, c in sorted(other_by_dim.items())},
            "by_retailer": {r: _rd(c) for r, c in sorted(other_by_retailer.items())},
            "by_month": by_month_rows(other_by_month),
        })

    return rows


def _build_buffer_scenarios(scenarios: list[dict]) -> dict:
    out = []
    for s in scenarios:
        out.append({
            "target_fill_rate": _rp(s["target_fill_rate"]),
            "achieved_fill_rate": _rp(s["actual_fill_rate_achieved"]),
            "total_cost": _rd(s["total_cost"]),
            "total_recovery": _rd(s["total_recovery"]),
            "recovery_pct": _rp(s["recovery_pct"] / 100.0),
            "by_dimension": {
                dim: {
                    "original": _rd(detail["original"]),
                    "simulated": _rd(detail["simulated"]),
                    "recovery": _rd(detail["recovery"]),
                    "recovery_pct": _rp(detail["recovery_pct"] / 100.0),
                }
                for dim, detail in s["by_dimension"].items()
            },
        })
    return {"scenarios": out}


def _build_validation(results: dict, rev_info: dict) -> dict:
    totals = {}
    for dim in ("forgone_revenue", "compliance_fines", "chargebacks", "deductions"):
        totals[dim] = _rd(results[dim]["total_cost"])
    totals["total"] = _rd(sum(totals.values()))
    return {
        "baseline_totals": totals,
        "shipped_revenue": _rd(rev_info["total_shipped"]),
        "overall_fill_rate": _rp(rev_info["overall_fill"]),
    }


def export_json(conn, results: dict, rev_info: dict, scenarios: list[dict],
                orders_by_month: list[dict], terms: dict, start_date: str, end_date: str) -> None:
    JSON_DIR.mkdir(parents=True, exist_ok=True)
    for f in JSON_DIR.glob("*.json"):
        f.unlink()

    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(DISTINCT sku) FROM raw.product_master")
        total_skus = cur.fetchone()[0]

    meta = _build_meta(rev_info, terms, start_date, end_date, total_skus=total_skus)
    outputs = {
        "meta.json": meta,
        "cost_summary.json": _build_cost_summary(results, rev_info["total_shipped"]),
        "cost_by_month.json": _build_cost_by_month(results),
        "cost_by_retailer.json": _build_cost_by_retailer(results),
        "cost_by_sku.json": _build_cost_by_sku(results, conn),
        "orders_by_month.json": orders_by_month,
        "buffer_scenarios.json": _build_buffer_scenarios(scenarios),
        "validation.json": _build_validation(results, rev_info),
    }

    sizes = {name: _write_json(JSON_DIR / name, payload) for name, payload in outputs.items()}

    summary_total = sum(r["total_cost"] for r in outputs["cost_summary.json"])
    val_total = outputs["validation.json"]["baseline_totals"]["total"]
    matches = abs(summary_total - val_total) < 1.0

    total_size = sum(sizes.values())
    print()
    print(f"  Exported {len(outputs)} JSON files to {JSON_DIR.relative_to(REPO)}/")
    for name, size in sizes.items():
        print(f"    {name:<32} {size / 1024:>8.1f} KB")
    print(f"    {'TOTAL':<32} {total_size / 1024:>8.1f} KB")
    print(f"    sanity check (<$1 diff): {'PASS' if matches else 'FAIL'}")
    if not matches:
        print(f"    WARNING: cost_summary total ${summary_total:,.2f} != validation total ${val_total:,.2f}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    print("Connecting to platform Postgres (local replica)...", flush=True)
    conn = pg_connect()

    print("Reading order lines...", flush=True)
    retailer = load_order_lines(conn, "retailer")
    distributor = load_order_lines(conn, "distributor")
    lines = retailer + distributor
    rev_info = revenue_and_fill(retailer, distributor)
    start_date, end_date = compute_time_window(conn)

    print("Pricing the four costs...", flush=True)
    charged = load_chargebacks(conn)
    terms = modeled_terms(charged)
    modeled = lines_to_model(lines, terms)
    results = {
        costs.FORGONE: costs.forgone_sales(lines),
        costs.FINES: costs.compliance_fines(modeled, terms),
        costs.CHARGEBACKS: costs.chargebacks(charged, SHORT_LOAD_FINES),
        costs.DEDUCTIONS: costs.deductions(load_deductions(conn), load_order_values(conn)),
    }
    for dim, res in results.items():
        if res["status"] != "priced":
            raise SystemExit(f"{dim} could not be fully priced, so nothing was written: {res['gaps']}")
        if "rows_counted" in res and not res["rows_counted"]:
            raise SystemExit(f"No {dim} row is for shipping short, so nothing was written: has the platform renamed a reason?")
        res["description"] = DESCRIPTIONS[dim]
    forgone_margin = costs.forgone_sales(lines, basis="margin")["total_cost"]

    print("Running buffer simulations...", flush=True)
    scenarios = costs.simulate_buffer(lines, results, terms, rev_info["overall_fill"], fined_lines=modeled)
    orders_by_month = orders_by_month_rows(lines)

    print("Writing cost database...", flush=True)
    write_cost_db(results, rev_info, scenarios, terms)

    print("Exporting JSON for React app...", flush=True)
    export_json(conn, results, rev_info, scenarios, orders_by_month, terms,
                start_date, end_date)

    conn.close()

    print_summary(results, rev_info, scenarios, forgone_margin)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
