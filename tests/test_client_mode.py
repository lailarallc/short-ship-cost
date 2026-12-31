"""Client-mode tests for Short-Ship Cost (checklist §6).

Skipped unless the shared ``lailara_engagement`` lib is installed. Fixtures
generated on the fly — no client identifiers, no committed data.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("lailara_engagement")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import client_mode  # noqa: E402

# L1 Walmart: ordered 100 shipped 90 -> short 10; price 10 margin 4.
# L2 Costco:  ordered 200 shipped 200 -> short 0.
# L3 Walmart: ordered 50  shipped 30 -> short 20; price 20 margin 8.
LEDGER = (
    "line_id,retailer,sku,ship_date,units_ordered,units_shipped,unit_price,unit_margin\n"
    "L1,Walmart,CHP-AS-001,2023-01-07,100,90,10,4\n"
    "L2,Costco,CHP-AS-001,2023-01-14,200,200,10,4\n"
    "L3,Walmart,CHP-PS-002,2023-01-21,50,30,20,8\n"
)


def _write(d: Path, text=LEDGER, name="shipments.csv"):
    p = d / name
    p.write_text(text, encoding="utf-8")
    return p


def _cfg(d: Path, basis="revenue", columns=None):
    import yaml
    p = d / "engagement.demo.yml"
    p.write_text(yaml.safe_dump({
        "client": {"name": "Cinderhaven Provisions (demo)"}, "engagement": {"id": "T-1"},
        "as_of_date": "2026-01-02", "demo": True,
        "basis": {"forgone_basis": basis}, "columns": columns or {}}), encoding="utf-8")
    return p


def test_revenue_basis(tmp_path):
    inp = _write(tmp_path)
    res = client_mode.run(str(_cfg(tmp_path, "revenue")), str(inp), str(tmp_path / "out"))
    assert res["status"] == "ok"
    assert res["total_forgone"] == 500.00        # 10*10 + 0 + 20*20
    assert res["total_shorted_units"] == 30
    assert res["fill_rate_pct"] == 91.43         # 320/350
    assert res["basis"] == "revenue"


def test_margin_basis_values_differently(tmp_path):
    inp = _write(tmp_path)
    res = client_mode.run(str(_cfg(tmp_path, "margin")), str(inp), str(tmp_path / "out"))
    assert res["status"] == "ok"
    assert res["total_forgone"] == 200.00        # 10*4 + 0 + 20*8
    assert res["basis"] == "margin"


def test_deliverable_prints_the_basis_word(tmp_path):
    inp = _write(tmp_path)
    res = client_mode.run(str(_cfg(tmp_path, "margin")), str(inp), str(tmp_path / "out"))
    html = Path(res["report"]).read_text(encoding="utf-8")
    assert "forgone (contribution margin)" in html
    assert "Forgone basis" in html and "contribution margin" in html   # provenance
    assert "DRAFT" in html


def test_window_label_tracks_ship_date_span_not_a_hardcode(tmp_path):
    """The rendered Window label must be the ACTUAL ship-date span, and must
    change when the data does — a hardcoded span (e.g. 'trailing 52 weeks')
    that happened to match the demo would pass a numbers-only check.

    Both halves: the label tracks the distinctive input, AND a plausible
    hardcoded default is absent. (Convention proven on trade-spend/retailer-
    deduction; the trade-spend bug survived because tests asserted numbers,
    never the window label text.)"""
    # Span A: the default ledger, ship dates Jan 07 – Jan 21, 2023.
    res_a = client_mode.run(str(_cfg(tmp_path, "revenue")), str(_write(tmp_path)),
                            str(tmp_path / "out_a"))
    html_a = Path(res_a["report"]).read_text(encoding="utf-8")
    assert "Window: ship dates Jan 07, 2023 to Jan 21, 2023" in html_a
    assert "Jun 15, 2024" not in html_a

    # Span B: a single line on a different date -> the label must move with it.
    ledger_b = ("line_id,retailer,sku,ship_date,units_ordered,units_shipped,unit_price,unit_margin\n"
                "L9,Walmart,CHP-AS-001,2024-06-15,100,90,10,4\n")
    res_b = client_mode.run(str(_cfg(tmp_path, "revenue")),
                            str(_write(tmp_path, text=ledger_b, name="ship_b.csv")),
                            str(tmp_path / "out_b"))
    html_b = Path(res_b["report"]).read_text(encoding="utf-8")
    assert "Window: ship dates Jun 15, 2024 to Jun 15, 2024" in html_b
    assert "Jan 07, 2023" not in html_b          # the label is not fixed to span A

    # Neither run may assert a data-independent trailing window it never computed.
    for html in (html_a, html_b):
        low = html.lower()
        assert "trailing 52" not in low and "52-week" not in low and "52 week" not in low
        assert "365d" not in low and "trailing 365" not in low


def test_margin_basis_requires_unit_margin_column(tmp_path):
    import pandas as pd
    inp = tmp_path / "shipments.csv"
    pd.read_csv(_write(tmp_path, name="tmp.csv")).drop(columns=["unit_margin"]).to_csv(inp, index=False)
    res = client_mode.run(str(_cfg(tmp_path, "margin")), str(inp), str(tmp_path / "out"))
    assert res["status"] == "blocked"
    assert "unit_margin" in Path(res["readiness_report"]).read_text(encoding="utf-8")


def test_revenue_basis_tolerates_absent_unit_margin(tmp_path):
    import pandas as pd
    inp = tmp_path / "shipments.csv"
    pd.read_csv(_write(tmp_path, name="tmp.csv")).drop(columns=["unit_margin"]).to_csv(inp, index=False)
    res = client_mode.run(str(_cfg(tmp_path, "revenue")), str(inp), str(tmp_path / "out"))
    assert res["status"] == "ok"
    assert res["total_forgone"] == 500.00


def test_missing_forgone_basis_declaration_errors(tmp_path):
    import yaml
    inp = _write(tmp_path)
    cfg = tmp_path / "engagement.demo.yml"
    cfg.write_text(yaml.safe_dump({
        "client": {"name": "x"}, "engagement": {"id": "y"}, "as_of_date": "2026-01-02",
        "demo": True, "columns": {}}), encoding="utf-8")   # no basis.forgone_basis
    with pytest.raises(Exception):
        client_mode.run(str(cfg), str(inp), str(tmp_path / "out"))


def test_missing_units_shipped_blocks(tmp_path):
    import pandas as pd
    inp = tmp_path / "shipments.csv"
    pd.read_csv(_write(tmp_path, name="tmp.csv")).drop(columns=["units_shipped"]).to_csv(inp, index=False)
    res = client_mode.run(str(_cfg(tmp_path, "revenue")), str(inp), str(tmp_path / "out"))
    assert res["status"] == "blocked"


def test_header_mapping(tmp_path):
    text = (
        "Order Line,retailer,sku,ship_date,Qty Ordered,Qty Shipped,Unit Cost,unit_margin\n"
        "L1,Walmart,CHP-AS-001,2023-01-07,100,90,10,4\n"
    )
    inp = _write(tmp_path, text=text)
    cfg = _cfg(tmp_path, "revenue", columns={"line_id": "Order Line", "units_ordered": "Qty Ordered",
                                             "units_shipped": "Qty Shipped", "unit_price": "Unit Cost"})
    res = client_mode.run(str(cfg), str(inp), str(tmp_path / "out"))
    assert res["status"] == "ok"
    assert res["total_forgone"] == 100.00


# --- The other costs, files and refusals ---------------------------------------

TERMS = "retailer,fine_basis,fine_rate,fill_target\nWalmart,shorted_value,0.03,0.95\n"
TAKEN = "retailer,reason,amount,date\nWalmart,promo,75.00,2023-02-10\n"
ORDERS = ("order_id,retailer,sku,units_ordered,unit_price,case_size\n"
          "P1,Walmart,A,10,120,12\nP2,UNFI,A,5,120,12\n")
SHIPPED = "order_id,sku,ship_date,units_shipped\nP1,A,2023-01-07,9\nP2,A,2023-01-09,4\n"


def _set(cfg, **more):
    import yaml
    cfg.write_text(yaml.safe_dump({**yaml.safe_load(cfg.read_text(encoding="utf-8")), **more}), encoding="utf-8")
    return cfg


def _page(res):
    return Path(res["report"]).read_text(encoding="utf-8")


def test_ledger_alone_prices_one_cost_and_names_the_other_three(tmp_path):
    res = client_mode.run(str(_cfg(tmp_path)), str(_write(tmp_path)), str(tmp_path / "out"))
    assert res["priced"] == ["forgone_revenue"]
    assert res["unpriced"] == ["compliance_fines", "chargebacks", "deductions"]
    assert res["total"] == 500.00
    assert "$500, with 1 of 4 costs fully priced" in _page(res)


def test_two_files_in_cases_match_one_file_in_units(tmp_path):
    cfg = _set(_cfg(tmp_path), quantities_in="cases", prices_per="case")
    two = client_mode.run(str(cfg), None, str(tmp_path / "two"), orders=str(_write(tmp_path, ORDERS, "o.csv")),
                          shipments=str(_write(tmp_path, SHIPPED, "s.csv")))
    one_file = ("line_id,retailer,sku,ship_date,units_ordered,units_shipped,unit_price\n"
                "1,Walmart,A,2023-01-07,120,108,10\n2,UNFI,A,2023-01-09,60,48,10\n")
    one = client_mode.run(str(_cfg(tmp_path)), str(_write(tmp_path, one_file)), str(tmp_path / "one"))
    for key in ("total_forgone", "total_shorted_units", "fill_rate_pct"):
        assert two[key] == one[key]
    assert two["total_forgone"] == 240.00
    assert "Walmart" in _page(two) and "UNFI" in _page(two)


def test_cases_with_no_case_size_stops(tmp_path):
    cfg = _set(_cfg(tmp_path), quantities_in="cases", prices_per="case")
    res = client_mode.run(str(cfg), str(_write(tmp_path)), str(tmp_path / "out"))
    assert res["status"] == "blocked"
    assert "case_size" in Path(res["readiness_report"]).read_text(encoding="utf-8")


def test_cases_need_the_price_declared_too(tmp_path):
    with pytest.raises(client_mode.ConfigError, match="prices_per"):
        client_mode.run(str(_set(_cfg(tmp_path), quantities_in="cases")), str(_write(tmp_path)), str(tmp_path / "out"))


def test_fine_terms_without_order_numbers_say_so(tmp_path):
    res = client_mode.run(str(_cfg(tmp_path)), str(_write(tmp_path)), str(tmp_path / "out"),
                          fine_terms=str(_write(tmp_path, TERMS, "terms.csv")))
    assert "compliance_fines" in res["unpriced"]
    assert "Needs the order number on each line for Walmart" in _page(res)


def test_a_fine_rate_typed_as_a_percent_stops(tmp_path):
    res = client_mode.run(str(_cfg(tmp_path)), str(_write(tmp_path)), str(tmp_path / "out"),
                          fine_terms=str(_write(tmp_path, TERMS.replace("0.03", "3"), "terms.csv")))
    assert res["status"] == "blocked"


def test_no_short_ship_deductions_is_zero_only_when_the_codes_are_declared(tmp_path):
    taken = str(_write(tmp_path, TAKEN, "d.csv"))
    res = client_mode.run(str(_cfg(tmp_path)), str(_write(tmp_path)), str(tmp_path / "a"), deductions=taken)
    assert res["costs"]["deductions"] is None
    assert any("promo" in q for q in res["questions"])
    cfg = _set(_cfg(tmp_path), short_ship_reasons={"deductions": ["shortage"]})
    res = client_mode.run(str(cfg), str(_write(tmp_path)), str(tmp_path / "b"), deductions=taken)
    assert res["costs"]["deductions"] == 0
    assert "Counted 0 short-ship rows of 1 in the file." in _page(res)


def test_deductions_are_priced_when_nothing_says_what_shipped(tmp_path):
    ledger = "line_id,retailer,sku,units_ordered,unit_price\nL1,Walmart,A,100,10\n"
    cfg = _set(_cfg(tmp_path), short_ship_reasons={"deductions": ["promo"]})
    res = client_mode.run(str(cfg), str(_write(tmp_path, ledger)), str(tmp_path / "out"),
                          deductions=str(_write(tmp_path, TAKEN, "d.csv")))
    assert res["status"] == "ok"
    assert res["priced"] == ["deductions"] and res["total"] == 75.00
    assert res["total_forgone"] is None and res["fill_rate_pct"] is None


def test_fines_and_chargebacks_together_raise_the_double_count(tmp_path):
    cfg = _set(_cfg(tmp_path), quantities_in="cases", prices_per="case", short_ship_reasons={"chargebacks": ["promo"]})
    res = client_mode.run(str(cfg), None, str(tmp_path / "out"), orders=str(_write(tmp_path, ORDERS, "o.csv")),
                          shipments=str(_write(tmp_path, SHIPPED, "s.csv")),
                          fine_terms=str(_write(tmp_path, TERMS, "terms.csv")),
                          chargebacks=str(_write(tmp_path, TAKEN, "c.csv")))
    assert res["costs"]["compliance_fines"] == pytest.approx(0.03 * 120)
    assert any("counts them twice" in q for q in res["questions"])


def test_an_unreadable_column_stops(tmp_path):
    res = client_mode.run(str(_cfg(tmp_path)), str(_write(tmp_path, LEDGER.replace(",90,", ",ninety,"))), str(tmp_path / "out"))
    assert res["status"] == "blocked"


def test_nothing_is_written_under_web(tmp_path):
    out = client_mode.WEB / "public" / "data" / "client"
    with pytest.raises(client_mode.ConfigError, match="web"):
        client_mode.run(str(_cfg(tmp_path)), str(_write(tmp_path)), str(out))
    assert not out.exists()


# --- One retailer's gap stays that retailer's gap ------------------------------

HEAD = "order_id,retailer,sku,units_ordered,units_shipped,unit_price,case_size\n"
DECLARED = {"short_ship_reasons": {"deductions": "shortage", "chargebacks": ["shortage"]}}


def _run(d, text=None, out="out", more=None, **files):
    paths = {k: str(_write(d, v, f"{k}.csv")) for k, v in files.items()}
    return client_mode.run(str(_set(_cfg(d), **DECLARED, **(more or {}))), str(_write(d, text)) if text else None,
                           str(d / out), **paths)


@pytest.mark.parametrize("line, more, asks", [
    ("P2,UNFI,A,10,5,,12", {}, "Needs the price on each line for UNFI"),
    ("P2,UNFI,A,10,5,120,", {"quantities_in": "cases", "prices_per": "case"}, "Needs units in a case for UNFI"),
])
def test_one_retailers_blank_does_not_stop_the_others(tmp_path, line, more, asks):
    res = _run(tmp_path, HEAD + "P1,Walmart,A,10,9,120,12\n" + line + "\n", more=more)
    assert res["status"] == "ok"
    assert res["partly"] == ["forgone_revenue"] and res["total_forgone"] == 120.00
    assert asks in _page(res)


def test_unfilled_fine_terms_leave_only_that_retailer_unpriced(tmp_path):
    res = _run(tmp_path, HEAD + "P1,Walmart,A,10,9,120,12\nP2,Costco,A,10,9,120,12\n",
               fine_terms="retailer,fine_basis,fine_rate\nWalmart,flat,50\nCostco,flat,\n")
    assert res["partly"] == ["compliance_fines"] and res["costs"]["compliance_fines"] == 50.0
    assert "fine terms for Costco" in _page(res)


def test_no_orders_means_fines_and_forgone_sales_are_unpriced(tmp_path):
    res = _run(tmp_path, fine_terms="retailer,fine_basis,fine_rate\nWalmart,flat,250\n",
               deductions="retailer,reason,amount\nWalmart,Shortage,75\n")
    assert res["priced"] == ["deductions"] and res["total"] == 75.00
    assert res["unpriced"] == ["forgone_revenue", "compliance_fines", "chargebacks"]
    assert _page(res).count("Needs orders and shipments.") >= 2


def test_a_repeated_order_line_is_a_question_not_a_shortage(tmp_path):
    res = _run(tmp_path, HEAD + "P1,Walmart,A,100,60,10,\nP1,Walmart,A,100,40,10,\nP2,Walmart,A,10,9,10,\n")
    assert res["total_forgone"] == 10.00 and res["partly"] == ["forgone_revenue"]
    assert any("order P1, item A" in q for q in res["questions"])


def test_short_ship_rows_with_no_amount_are_not_zero(tmp_path):
    res = _run(tmp_path, LEDGER, chargebacks="retailer,reason,amount\nWalmart,shortage,\nWalmart,promo,5\n")
    assert res["costs"]["chargebacks"] is None


def test_a_row_with_no_reason_leaves_the_cost_part_priced(tmp_path):
    res = _run(tmp_path, LEDGER, deductions="retailer,reason,amount\nWalmart,SHORTAGE,100\nWalmart,,500\n")
    assert res["costs"]["deductions"] == 100 and "deductions" in res["partly"]
    assert "Needs a reason on every row for Walmart" in _page(res)


def test_a_deduction_is_not_shared_over_only_the_priced_items(tmp_path):
    res = _run(tmp_path, HEAD + "P1,Walmart,A,10,10,10,\nP1,Walmart,B,10,10,,\n",
               deductions="retailer,reason,amount,order_id\nWalmart,shortage,100,P1\n")
    detail = Path(res["detail_csv"]).read_text(encoding="utf-8")
    assert "Deductions,Walmart,Not tied to an item,Not tied to a month,100.00" in detail


def test_a_blank_item_does_not_crash_the_run(tmp_path):
    rows = "".join(f"L{i},Walmart,{'' if i == 1 else 'A'},2023-01-07,10,9,10,4\n" for i in range(1, 61))
    res = _run(tmp_path, LEDGER.split("\n")[0] + "\n" + rows)
    assert res["status"] == "ok" and res["total_forgone"] == 600.00
