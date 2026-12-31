"""Client-mode CLI for Short-Ship Cost.

Prices what a client's short shipments cost, from the client's own files, with
the same engine that prices the demo (engine/costs.py). This file only reads
files, checks them, and writes the report. It works nothing out itself.

Four costs: forgone sales, compliance fines, chargebacks and deductions. Each is
priced if the files allow it. One that can't be priced reads "Not priced" and
names the missing file and where that file usually comes from. It is never a
zero and never a guess.

The forgone-value basis (wholesale revenue or contribution margin) is a REQUIRED
declaration and is printed next to the figure, so a revenue number can never be
read as margin.

Files (see INPUT-SPEC.md). Orders and shipments come as one file or two; the
rest are optional:

    python client_mode.py --config engagement.yml --input client-data/shipments.csv
    python client_mode.py --config engagement.yml --orders client-data/orders.csv \
        --shipments client-data/shipments.csv [--fine-terms F] [--chargebacks F] \
        [--deductions F] [--out client-output] [--final]

Writes a one-page Short-Ship Cost Summary (HTML with a print style) and two CSVs.
Stops with a Data Readiness Report when a file can't be read or nothing can be
priced. Refuses to write anywhere under web/, which is published.
"""

from __future__ import annotations

import argparse
import csv as _csv
import html
import math
from pathlib import Path

from lailara_engagement import (
    ColumnSpec,
    ConfigError,
    PreflightSpec,
    build_provenance,
    load_config,
    read_table,
    run_preflight,
    validation_status_label,
    write_report,
)
from lailara_engagement import palette as P
from lailara_engagement.pos import to_frame
from lailara_engagement.preflight import Finding
from lailara_engagement.provenance import Provenance

from engine import costs

TOOL = "short-ship-cost"
TOOL_VERSION = "2.0"
WEB = Path(__file__).resolve().parent / "web"
FORGONE_BASES = {"revenue": "wholesale revenue", "margin": "contribution margin"}
LABELS = {costs.FORGONE: "Forgone sales", costs.FINES: "Compliance fines",
          costs.CHARGEBACKS: "Chargebacks", costs.DEDUCTIONS: "Deductions"}
NO_ITEM, NO_MONTH, NOT_PRICED = "Not tied to an item", "Not tied to a month", "Not priced"
ON_PAGE = 6  # rows a table shows on the page; the CSVs have every row


# ---------------------------------------------------------------------------
# What the config declares
# ---------------------------------------------------------------------------

def resolve_forgone_basis(config) -> str:
    name = (config.basis or {}).get("forgone_basis") or config.raw.get("forgone_basis")
    if not name:
        raise ConfigError(["`basis.forgone_basis` is required: set 'revenue' (wholesale "
                           "price) or 'margin' (contribution margin) so the forgone value "
                           "prints its basis"])
    if name not in FORGONE_BASES:
        raise ConfigError([f"`basis.forgone_basis` {name!r} must be one of {sorted(FORGONE_BASES)}"])
    return name


def resolve_quantities(config) -> tuple[str, str]:
    """What the quantities count, and what a price is for. Neither is guessed."""
    quantity = config.raw.get("quantities_in", "units")
    price = config.raw.get("prices_per", "unit" if quantity == "units" else None)
    if quantity not in ("units", "cases"):
        raise ConfigError([f"`quantities_in` {quantity!r} must be 'units' or 'cases'"])
    if price not in ("unit", "case"):
        raise ConfigError(["`prices_per` must be 'unit' or 'case', and is required when `quantities_in` is "
                           "'cases': a case price read as a unit price is wrong by the size of the case"])
    return quantity, price


def _norm(value) -> str:
    return str(value).strip().casefold()


# ---------------------------------------------------------------------------
# Reading files
# ---------------------------------------------------------------------------

def _col(name, dtype="string", **kw) -> ColumnSpec:
    return ColumnSpec(name=name, dtype=dtype, spec_ref="INPUT-SPEC", **kw)


def _optional(name, dtype="number", **kw) -> ColumnSpec:
    """A column a file may lack, or leave blank for some rows. The engine names what a blank leaves unpriced."""
    if dtype == "number":
        kw.setdefault("not_negative", True)
    return _col(name, dtype, required=False, allow_blank=True, **kw)


ORDER_COLS = [
    _optional("units_ordered"), _optional("unit_price", description="wholesale price"),
    _optional("unit_margin"), _optional("unit_cost"), _optional("case_size"),
]
SHIP_COLS = [_optional("ship_date", "date"), _optional("units_shipped")]
KEY_COLS = [_col("retailer", required=True), _col("sku", "identifier", required=True)]
SPECS = {
    "input": [*KEY_COLS, _optional("order_id", "identifier"), *ORDER_COLS, *SHIP_COLS],
    "orders": [_col("order_id", "identifier", required=True), *KEY_COLS, *ORDER_COLS],
    "shipments": [_col("order_id", "identifier", required=True), _col("sku", "identifier", required=True), *SHIP_COLS],
    "fine_terms": [_col("retailer", required=True, unique=True), _col("fine_basis", required=True, allow_blank=True),
                   _col("fine_rate", "number", required=True, allow_blank=True, not_negative=True),
                   _optional("fill_target")],
    **dict.fromkeys(("chargebacks", "deductions"), [
        _col("retailer", required=True), _col("reason", required=True, allow_blank=True),
        _col("amount", "number", required=True, allow_blank=True), _optional("date", "date"),
        _optional("sku", "identifier"), _optional("order_id", "identifier")]),
}


class Files:
    """The client's files, checked and read. Collects what stops the run and what has to be asked."""

    def __init__(self, config, paths: dict[str, str]):
        self.config = config
        self.reads, self.reports, self.rows = {}, {}, {}
        self.questions: list[str] = []
        for kind, path in paths.items():
            read = read_table(path)
            spec = PreflightSpec(tool=TOOL, version=TOOL_VERSION, columns=list(SPECS[kind]))
            if kind == "input":
                # A line needs a key of its own, unless order number and item give it one.
                mapped = run_preflight(read, spec, config).column_mapping
                spec.columns.insert(0, _col("line_id", "identifier", required=mapped["order_id"] is None, unique=True))
            report = run_preflight(read, spec, config)
            self.reads[kind], self.reports[kind] = read, report
            if report.passed:
                self.rows[kind] = [{k: _value(v) for k, v in row.items()}
                                   for row in to_frame(read, report, spec).to_dict("records")]

    def stop(self, kind: str, category: str, message: str, column: str | None = None):
        report = self.reports[kind]
        report.findings.append(Finding(severity="error", category=category, message=message, column=column,
                                       spec_ref="INPUT-SPEC"))
        report.status, report.passed = "failed", False

    @property
    def blocked(self) -> list[str]:
        return [kind for kind, report in self.reports.items() if not report.passed]

    @property
    def n_warnings(self) -> int:
        return sum(r.n_warnings for r in self.reports.values())


def _value(v):
    """A blank cell, number or date is None. A date is its ISO text."""
    if v is None or v == "" or (isinstance(v, float) and math.isnan(v)):
        return None
    if hasattr(v, "strftime"):
        return None if v != v else v.strftime("%Y-%m-%d")
    return v


def load_lines(files: Files, quantity: str, price_per: str) -> list[dict]:
    """The client's order lines, as the engine takes them."""
    if "input" in files.reports:
        lines = files.rows.get("input", [])
        _question_repeats(files, lines)
    else:
        lines = _match_shipments(files)
    out = []
    for L in lines:
        line = {"partner": L["retailer"] or "(unspecified)", "item": L["sku"] or costs.NO_ITEM,
                "order_id": L.get("order_id"), "lacks": L.get("lacks"),
                **{k: L.get(k) for k in ("ship_date", "units_ordered", "units_shipped", "unit_price", "unit_margin",
                                         "unit_cost", "case_size")}}
        if "case" in (quantity[:4], price_per) and not line["case_size"]:
            line["lacks"] = ("case_size",)
            out.append(line)
            continue
        if quantity == "cases":
            for k in ("units_ordered", "units_shipped"):
                line[k] = None if line[k] is None else line[k] * line["case_size"]
        if price_per == "case":
            for k in ("unit_price", "unit_margin", "unit_cost"):
                line[k] = None if line[k] is None else line[k] / line["case_size"]
        out.append(line)
    return out


def _question_repeats(files: Files, lines: list[dict]):
    """In one file, a repeated order line may be two lines or one shipped in parts. Without a line_id it can't be told."""
    seen: dict[tuple, list] = {}
    for L in lines:
        if not L.get("line_id") and L.get("order_id"):
            seen.setdefault((L["retailer"], L["order_id"], L["sku"]), []).append(L)
    repeats = {k: group for k, group in seen.items() if len(group) > 1}
    for group in repeats.values():
        for L in group:
            L["lacks"] = ("repeats",)
    if repeats:
        _, order, item = next(iter(repeats))
        files.questions.append(f"{len(repeats):,} order lines are listed more than once (first: order {order}, item "
                               f"{item}). Is each row a line of its own, or one line shipped in parts? They are not "
                               "priced until that is settled.")


def _match_shipments(files: Files) -> list[dict]:
    """Order lines with what shipped against them. Several shipments of a line are added up."""
    shipped: dict[tuple, dict] = {}
    for s in files.rows.get("shipments", []):
        if not s["order_id"] or not s["sku"]:
            continue
        key = (s["order_id"], s["sku"])
        if key in shipped:
            have = shipped[key]
            both = (have.get("units_shipped"), s.get("units_shipped"))
            have["units_shipped"] = None if None in both else sum(both)
            have["ship_date"] = max(filter(None, (have.get("ship_date"), s.get("ship_date"))), default=None)
        else:
            shipped[key] = dict(s)

    ordered: dict[tuple, dict] = {}
    for i, o in enumerate(files.rows.get("orders", []), 2):
        # A blank order number or item matches nothing, so the row stands alone.
        key = (o["order_id"], o["sku"]) if o["order_id"] and o["sku"] else (f"on row {i}", o["sku"] or "blank")
        if key not in ordered:
            ordered[key] = dict(o)
            continue
        have = ordered[key]
        if any(have.get(k) != o.get(k) for k in ("retailer", "unit_price", "unit_margin", "unit_cost", "case_size")):
            files.stop("orders", "conflicting-lines", f"Order {key[0]} lists item {key[1]} more than once, with "
                       "different prices or details. Say which is right.")
            return []
        both = (have.get("units_ordered"), o.get("units_ordered"))
        have["units_ordered"] = None if None in both else sum(both)

    if "shipments" in files.rows:
        lost = [k for k in ordered if k not in shipped]
        if lost:
            files.questions.append(
                f"{len(lost):,} of {len(ordered):,} order lines have no matching shipment (first: order {lost[0][0]}, "
                f"item {lost[0][1]}). Did they ship nothing, or are they missing from the shipment file? They are "
                "not priced until that is settled.")
        extra = [k for k in shipped if k not in ordered]
        if extra:
            files.questions.append(
                f"{len(extra):,} shipped lines have no matching order (first: order {extra[0][0]}, item {extra[0][1]}). "
                "They are left out.")
    return [{**o, **{k: shipped.get(key, {}).get(k) for k in ("ship_date", "units_shipped")}}
            for key, o in ordered.items()]


def load_terms(files: Files, partners: set[str]) -> dict[str, tuple] | None:
    if "fine_terms" not in files.rows:
        return None
    terms = {}
    for r in files.rows["fine_terms"]:
        name, basis, rate, target = r["retailer"], r["fine_basis"], r["fine_rate"], r.get("fill_target")
        needs_target = basis in ("po_cogs", "shorted_value")
        if not name or basis is None or rate is None or (needs_target and target is None):
            files.questions.append(f"The fine terms for {name or 'a row with no retailer'} are not filled in. "
                                   "Its fines are not priced.")
        elif basis not in costs.FINE_NEEDS:
            files.stop("fine_terms", "unknown-fine-basis", f"{name}: fine_basis {basis!r} is not one of "
                       f"{', '.join(sorted(costs.FINE_NEEDS))}.", "fine_basis")
        elif basis != "flat" and rate > 1:
            files.stop("fine_terms", "fine-rate", f"{name}: fine_rate {rate} has to be a share, such as 0.03 for 3%.", "fine_rate")
        elif needs_target and target > 1:
            files.stop("fine_terms", "fill-target", f"{name}: fill_target {target} has to be a share, such as 0.95 for 95%.", "fill_target")
        else:
            terms[name] = (basis, rate, target or 0.0)
    strangers = sorted(set(terms) - partners)
    if strangers:
        files.questions.append(f"The fine terms name {', '.join(strangers)}, which the orders don't. "
                               "Is a retailer spelled two ways?")
    return terms


def load_taken(files: Files, kind: str) -> list[dict] | None:
    """Chargebacks or deductions, as the engine takes them."""
    if kind not in files.rows:
        return None
    rows = files.rows[kind]
    amounts = [r["amount"] for r in rows if r["amount"] is not None]
    sign = 1
    if amounts and max(amounts) <= 0 and min(amounts) < 0:
        sign = -1
        files.questions.append(f"Every amount in the {kind} file is negative. They are read as money taken.")
    elif amounts and min(amounts) < 0:
        files.questions.append(f"Some amounts in the {kind} file are negative. They are read as money given back, "
                               "and lower the figure.")
    return [{"partner": r["retailer"] or "(unspecified)", "order_id": r.get("order_id"), "item": r.get("sku"),
             "month": r["date"][:7] if r.get("date") else None, "reason": _norm(r["reason"] or ""),
             "amount": None if r["amount"] is None else r["amount"] * sign} for r in rows]


def price_taken(files: Files, kind: str, lines: list[dict]) -> dict:
    rows = load_taken(files, kind)
    declared = (files.config.raw.get("short_ship_reasons") or {}).get(kind)
    if isinstance(declared, str):
        declared = [declared]
    reasons = {_norm(r) for r in declared} if declared else costs.SHORT_SHIP
    if rows and not declared and not any(r["reason"] in reasons for r in rows):
        found = sorted({r["reason"] or "(blank)" for r in rows})
        files.questions.append(f"Which reason codes in the {kind} file mean shipped short? It uses: "
                               f"{', '.join(found[:12])}{' and more' if len(found) > 12 else ''}.")
        return costs.unpriced(kind, [costs.gap("reasons")])
    if kind == costs.CHARGEBACKS:
        return costs.chargebacks(rows, reasons)
    return costs.deductions(rows, costs.order_values(lines), reasons)


# ---------------------------------------------------------------------------
# The one-page report
# ---------------------------------------------------------------------------

def _fmt_dollars(v):
    return NOT_PRICED if v is None else f"${v:,.0f}"


def _names(dimensions) -> str:
    names = [LABELS[d].lower() for d in dimensions]
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _missing(result: dict) -> str:
    """What a cost still needs, in a sentence or two."""
    needs: dict[tuple, list] = {}
    for g in result["gaps"]:
        needs.setdefault((g["missing"], g["source"]), []).append(g["partner"])
    out = []
    for (missing, source), partners in needs.items():
        who = sorted(p for p in partners if p)
        shown = f" for {', '.join(who[:4])}{f' and {len(who) - 4} more' if len(who) > 4 else ''}" if who else ""
        out.append(f"Needs {missing}{shown}. Usual source: {source}.")
    return " ".join(out)


def _counted(result: dict) -> str:
    if "rows_read" not in result:
        return ""
    return f"Counted {result['rows_counted']:,} short-ship rows of {result['rows_read']:,} in the file."


def _headline(total: dict) -> tuple[str, str]:
    n = len(total["priced"])
    left = []
    if total["partly"]:
        left.append(f"{_names(total['partly']).capitalize()}: priced for only part of the orders.")
    if total["unpriced"]:
        left.append(f"Not in this figure: {_names(total['unpriced'])}.")
    head = f"{_fmt_dollars(total['amount'])}, " + (
        "all four costs priced" if n == 4 else f"with {n} of 4 costs fully priced")
    return head, " ".join(left)


def _deliverable_html(config, results, total, margin, units, retailers, items, basis, window_label, questions,
                      limitations, provenance: Provenance, *, draft: bool) -> str:
    esc = html.escape
    basis_word = FORGONE_BASES[basis]
    head, left_out = _headline(total)
    forgone = results[costs.FORGONE]["total_cost"]

    def cost_row(name, result, note=""):
        state = "" if result["status"] == "priced" else " class=ll-gap"
        amount = _fmt_dollars(result["total_cost"]) + (" (part)" if result["status"] == "partly" else "")
        text = " ".join(filter(None, (note, _counted(result), _missing(result))))
        return f"<tr{state}><td>{esc(name)}</td><td class=num>{amount}</td><td>{esc(text)}</td></tr>"

    four = "".join(cost_row(LABELS[d], r, f"At {basis_word}." if d == costs.FORGONE else "") for d, r in results.items())
    if basis == "revenue":
        four += cost_row("Margin on forgone sales", margin, "Part of forgone sales, so not added to the total.")

    def more(n, what):
        return f"<p class=ll-more>{n - ON_PAGE:,} more {what} in the CSV.</p>" if n > ON_PAGE else ""

    def part(r, key):
        return " (part)" if key in r["part_priced"] else ""

    by_retailer = "".join(
        f"<tr><td>{esc(r['retailer'])}</td><td class=num>{'' if r['fill_rate_pct'] == '' else format(r['fill_rate_pct'], '.2f') + '%'}{part(r, 'fill_rate')}</td>"
        + "".join(f"<td class=num>{_fmt_dollars(r[d])}{part(r, d)}</td>" for d in results) + "</tr>" for r in retailers[:ON_PAGE])
    on_lines = f" · order lines left out: {units['left_out']:,}" if units["left_out"] else ""
    by_item = "".join(f"<tr><td>{esc(i)}</td><td class=num>{_fmt_dollars(v)}</td></tr>" for i, v in items[:ON_PAGE])
    items_table = f"""<section class=ll-section>
  <h2 class=ll-h2>Largest items</h2>
  <table class=ll-table><thead><tr><th>Item</th><th class=num>Priced so far</th></tr></thead><tbody>{by_item}</tbody></table>
  {more(len(items), "items")}
</section>""" if items else ""
    asks = f"""<section class=ll-section>
  <h2 class=ll-h2>Questions to settle</h2>
  <ul class=ll-limitations>{"".join(f"<li>{esc(q)}</li>" for q in questions)}</ul>
</section>""" if questions else ""
    lim = "".join(f"<li>{esc(x)}</li>" for x in limitations)
    return f"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>Short-Ship Cost Summary: {esc(config.client_name)}</title><style>{_css(draft)}</style></head>
<body class="{'ll-draft' if draft else ''}"><main class=ll-page>
<header class=ll-header>
  <div class=ll-eyebrow>Lailara LLC · Short-Ship Cost</div>
  <h1 class=ll-title>Short-Ship Cost Summary</h1>
  <div class=ll-client>
    <div><span class=ll-k>Client</span> {esc(config.client_name)}</div>
    <div><span class=ll-k>Engagement</span> {esc(config.engagement_id)}</div>
    <div><span class=ll-k>As of</span> {esc(config.as_of_date.isoformat())}</div>
    <div><span class=ll-k>Prepared by</span> {esc(config.prepared_by)}</div>
  </div>
</header>
<section class=ll-banner>
  <div class=ll-score>{esc(head)}</div>
  {f"<div>{esc(left_out)}</div>" if left_out else ""}
  {f"<div>{_fmt_dollars(forgone)} forgone ({esc(basis_word)})</div>" if forgone is not None else ""}
  {f"<div>{units['fill'] * 100:.2f}% fill rate by units · {units['short']:,.0f} units short{on_lines}</div>" if units["ordered"] else ""}
  <div class=ll-basis>Basis: forgone value at <strong>{esc(basis_word)}</strong> · Window: {esc(window_label)}</div>
</section>
<section class=ll-section>
  <h2 class=ll-h2>The four costs</h2>
  <table class=ll-table><thead><tr><th>Cost</th><th class=num>Amount</th><th>What it rests on</th></tr></thead><tbody>{four}</tbody></table>
</section>
<section class=ll-section>
  <h2 class=ll-h2>By retailer</h2>
  <div class=ll-scroll><table class=ll-table><thead><tr><th>Retailer</th><th class=num>Fill rate</th>
  {"".join(f"<th class=num>{LABELS[d]}</th>" for d in results)}</tr></thead><tbody>{by_retailer}</tbody></table></div>
  {more(len(retailers), "retailers")}
</section>
{items_table}
{asks}
<section class=ll-section>
  <h2 class=ll-h2>Data limitations</h2>
  <ul class=ll-limitations>{lim}</ul>
</section>
{provenance.to_html()}
</main></body></html>"""


def _css(draft: bool) -> str:
    draft_css = (
        ".ll-draft::before{content:'DRAFT';position:fixed;top:50%;left:50%;"
        "transform:translate(-50%,-50%) rotate(-32deg);font-family:var(--s);"
        "font-size:22vw;font-weight:700;color:rgba(204,16,10,.06);z-index:0;"
        "pointer-events:none;white-space:nowrap}" if draft else ""
    )
    return f"""
:root{{--s:{P.LL_SERIF};--f:{P.LL_SANS}}}
*{{box-sizing:border-box}}
body{{margin:0;background:{P.LL_CANVAS};color:{P.LL_TEXT};font-family:var(--f);line-height:1.6}}
.ll-page{{position:relative;z-index:1;max-width:{P.LL_MAX_WIDTH};margin:0 auto;padding:48px 24px}}
.ll-header{{border-bottom:1px solid {P.LL_GRIDLINE};padding-bottom:24px;margin-bottom:24px}}
.ll-eyebrow{{font-size:12px;letter-spacing:.04em;text-transform:uppercase;color:{P.LL_RED};font-weight:600}}
.ll-title{{font-family:var(--s);font-weight:700;color:{P.LL_INK};font-size:34px;margin:8px 0 16px}}
.ll-client{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px 24px;font-size:14px}}
.ll-k{{display:block;color:{P.LL_TEXT_SEC};font-size:11px;text-transform:uppercase;letter-spacing:.04em}}
.ll-banner{{border-radius:2px;padding:16px 20px;margin-bottom:32px;background:{P.LL_RED_SURFACE};color:{P.LL_RED_DARK}}}
.ll-score{{font-family:var(--s);font-weight:700;font-size:22px}}
.ll-basis{{font-size:12px;color:{P.LL_TEXT_SEC};margin-top:8px}}
.ll-section{{margin:0 0 32px}}
.ll-h2{{font-family:var(--s);font-weight:700;color:{P.LL_INK};font-size:22px;
margin:0 0 12px;padding-bottom:6px;border-bottom:1px solid {P.LL_GRIDLINE}}}
.ll-table{{width:100%;border-collapse:collapse;font-size:14px}}
.ll-table th{{text-align:left;background:{P.LL_CHICAGO};color:#fff;padding:8px 12px}}
.ll-table td{{padding:8px 12px;border-bottom:1px solid {P.LL_GRIDLINE}}}
.ll-limitations{{margin:0;padding-left:20px}}.ll-limitations li{{margin-bottom:6px}}
.ll-table td{{vertical-align:top}}.ll-table th.num{{text-align:right}}.ll-gap td{{color:{P.LL_TEXT_SEC}}}
.ll-scroll{{overflow-x:auto}}.ll-prov-inputs .mono{{word-break:break-all}}.ll-more{{font-size:13px;color:{P.LL_TEXT_SEC};margin:8px 0 0}}
.num{{text-align:right;font-variant-numeric:tabular-nums}}
.ll-provenance{{margin-top:40px;background:{P.LL_CARD_BG};color:{P.LL_CARD_TEXT};
padding:20px 24px;border-radius:2px;font-size:13px}}
.ll-prov-title{{font-family:var(--s);font-weight:700;font-size:16px;margin-bottom:8px}}
.ll-provenance div{{margin-bottom:4px;color:{P.LL_CARD_SUBTITLE}}}
.ll-provenance strong{{color:{P.LL_CARD_TEXT}}}
.ll-prov-inputs{{width:100%;border-collapse:collapse;margin-top:8px}}
.ll-prov-inputs th{{text-align:left;border-bottom:1px solid rgba(255,255,255,.12);padding:4px 8px;color:{P.LL_CARD_MUTED}}}
.ll-prov-inputs td{{padding:4px 8px;border-bottom:1px solid rgba(255,255,255,.08);color:{P.LL_CARD_SUBTITLE}}}
.ll-prov-brand{{margin-top:12px;font-family:var(--s);color:{P.LL_CARD_MUTED}}}
{draft_css}
@page{{size:letter;margin:.45in}}
@media print{{
*{{-webkit-print-color-adjust:exact;print-color-adjust:exact}}
body{{background:#fff;font-size:9.5px;line-height:1.35}}
.ll-page{{padding:0;max-width:none}}
.ll-header{{padding-bottom:6px;margin-bottom:8px}}
.ll-title{{font-size:20px;margin:2px 0 6px}}
.ll-client{{grid-template-columns:repeat(4,1fr);font-size:9.5px}}
.ll-eyebrow,.ll-k,.ll-basis,.ll-more{{font-size:8px}}.ll-more{{margin:2px 0 0}}
.ll-banner{{padding:8px 12px;margin-bottom:8px}}.ll-score{{font-size:15px}}
.ll-section{{margin-bottom:8px;break-inside:avoid}}
.ll-h2{{font-size:12px;margin-bottom:3px;padding-bottom:2px}}
.ll-table{{font-size:9px}}.ll-table th,.ll-table td{{padding:2px 6px}}
.ll-limitations li{{margin-bottom:1px}}
.ll-provenance{{margin-top:8px;padding:6px 10px;font-size:8px;break-inside:avoid}}
.ll-prov-title{{font-size:10px;margin-bottom:2px}}.ll-provenance div{{margin-bottom:0}}
.ll-prov-inputs{{margin-top:2px}}.ll-prov-inputs th,.ll-prov-inputs td{{padding:1px 4px}}
.ll-prov-brand{{margin-top:2px}}
}}
"""


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

def _out_dir(out_dir: str) -> Path:
    out = Path(out_dir).resolve()
    if out == WEB or WEB in out.parents:
        raise ConfigError([f"refusing to write to {out}: everything under web/ is published. Use client-output/"])
    return out


def _window(lines: list[dict]) -> str:
    days = sorted(L["ship_date"] for L in lines if L["ship_date"])
    if not days:
        return "no ship dates in the files"
    from datetime import date
    first, last = (date.fromisoformat(d).strftime("%b %d, %Y") for d in (days[0], days[-1]))
    return f"ship dates {first} to {last}"


def _retailer_rows(lines: list[dict], results: dict) -> list[dict]:
    partners = {L["partner"] for L in lines} | {r["retailer"] for res in results.values() for r in res["by_retailer"]}
    rows = []
    for p in partners:
        u = costs.units([L for L in lines if L["partner"] == p])
        known = bool(u["ordered"])
        rows.append({"retailer": p,
                     "units_ordered": round(u["ordered"]) if known else "",
                     "units_shipped": round(u["shipped"]) if known else "",
                     "shorted_units": round(u["short"]) if known else "",
                     "fill_rate_pct": round(u["fill"] * 100, 2) if known else "",
                     **{d: costs.cost_for(res, p) for d, res in results.items()},
                     "part_priced": [d for d, res in results.items() if costs.partly_for(res, p)]
                     + (["fill_rate"] if known and u["left_out"] else [])})
    rows.sort(key=lambda r: ([-(r[d] or 0) for d in results], r["retailer"]))
    return rows


def _write_csv(path: Path, header: list[str], rows: list[dict]) -> str:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = _csv.DictWriter(fh, fieldnames=header)
        w.writeheader()
        w.writerows(rows)
    return str(path)


def _money(v):
    return NOT_PRICED.lower() if v is None else f"{v:.2f}"


def run(config_path: str, input_path: str | None, out_dir: str, *, orders: str | None = None,
        shipments: str | None = None, fine_terms: str | None = None, chargebacks: str | None = None,
        deductions: str | None = None, final: bool = False) -> dict:
    out = _out_dir(out_dir)
    config = load_config(config_path)
    basis = resolve_forgone_basis(config)
    quantity, price_per = resolve_quantities(config)
    if input_path and (orders or shipments):
        raise ConfigError(["give one file with --input, or two with --orders and --shipments, not both"])
    if shipments and not orders:
        raise ConfigError(["--shipments needs --orders: a shipment alone doesn't say what was ordered"])
    paths = {"input": input_path, "orders": orders, "shipments": shipments, "fine_terms": fine_terms,
             "chargebacks": chargebacks, "deductions": deductions}
    paths = {k: v for k, v in paths.items() if v}
    if not paths:
        raise ConfigError(["no files given"])

    files = Files(config, paths)
    results = {}
    if not files.blocked:
        lines = load_lines(files, quantity, price_per)
        terms = load_terms(files, {L["partner"] for L in lines})
        if not files.blocked:
            results = {
                costs.FORGONE: costs.forgone_sales(lines, basis=basis, round_lines=True),
                costs.FINES: costs.compliance_fines(lines, terms),
                costs.CHARGEBACKS: price_taken(files, costs.CHARGEBACKS, lines),
                costs.DEDUCTIONS: price_taken(files, costs.DEDUCTIONS, lines),
            }
            taken = [d for d in (costs.CHARGEBACKS, costs.DEDUCTIONS) if results[d]["total_cost"]]
            if results[costs.FINES]["total_cost"] and taken:
                files.questions.append(f"Are the fines collected through the {_names(taken)}? The fines here are worked "
                                       "out from the terms. If they are the same money, the total counts them twice.")
            if all(r["status"] == "unpriced" for r in results.values()):
                first = next(iter(files.reports))
                for need in dict.fromkeys(g["need"] for g in results[costs.FORGONE]["gaps"]):
                    files.stop(first, "nothing-to-price", "None of the four costs can be priced from these files. "
                               f"Missing for forgone sales: {need} ({costs.SOURCES[need][0]}).", need)

    out.mkdir(parents=True, exist_ok=True)
    status = next((r.status for r in files.reports.values() if r.status == "failed"),
                  "warnings" if files.n_warnings else "clean")
    provenance = build_provenance(
        tool=TOOL, tool_version=TOOL_VERSION, inputs=list(files.reads.values()), config=config,
        validation_status=validation_status_label(status, files.n_warnings),
        extra={"Forgone basis": FORGONE_BASES[basis]})
    if files.blocked:
        written = [write_report(files.reports[kind], config, str(out), provenance=provenance, draft=not final,
                                basename="data-readiness-report" + ("" if i == 0 else f"-{kind.replace('_', '-')}"),
                                title="Short-Ship Data Readiness Report")["html"]
                   for i, kind in enumerate(files.blocked)]
        return {"status": "blocked", "readiness_report": written[0], "readiness_reports": written}

    total, units = costs.total(results), costs.units(lines)
    margin = costs.forgone_sales(lines, basis="margin", round_lines=True)
    retailers = _retailer_rows(lines, results)
    items = [(NO_ITEM if i == costs.NO_ITEM else i, v) for i, v in costs.by_item(results)]
    limitations = [f.message for r in files.reports.values() for f in r.findings if f.severity == "warning"]
    if not limitations:
        limitations.append("No warnings. The files passed every check.")

    by_retailer = _write_csv(out / "short-ship-by-retailer.csv",
                             ["retailer", "units_ordered", "units_shipped", "shorted_units", "fill_rate_pct", *results, "part_priced"],
                             [{**r, **{d: _money(r[d]) for d in results}, "part_priced": "; ".join(r["part_priced"])}
                              for r in retailers])
    detail = _write_csv(out / "short-ship-detail.csv", ["cost", "retailer", "item", "month", "amount"], [
        {"cost": LABELS[r["dimension"]], "retailer": r["partner"], "item": NO_ITEM if r["item"] == costs.NO_ITEM else r["item"],
         "month": r["month"] or NO_MONTH, "amount": f"{r['cost']:.2f}"} for r in costs.detail(results)])
    report = out / "short-ship-cost-summary.html"
    report.write_text(_deliverable_html(config, results, total, margin, units, retailers, items, basis, _window(lines),
                                        files.questions, limitations, provenance, draft=not final), encoding="utf-8")
    forgone = results[costs.FORGONE]["total_cost"]
    return {"status": "ok", "basis": basis, "n_lines": len(lines),
            "total_forgone": None if forgone is None else round(forgone, 2),
            "total_shorted_units": round(units["short"]) if units["ordered"] else None,
            "fill_rate_pct": round(units["fill"] * 100, 2) if units["ordered"] else None,
            "total": round(total["amount"], 2), "priced": total["priced"], "partly": total["partly"],
            "unpriced": total["unpriced"], "costs": {d: r["total_cost"] for d, r in results.items()},
            "questions": files.questions, "n_warnings": files.n_warnings,
            "report": str(report), "csv": by_retailer, "detail_csv": detail}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="short-ship-cost client mode")
    ap.add_argument("--config", required=True)
    ap.add_argument("--input", help="orders and shipments in one file")
    for name in ("orders", "shipments", "fine-terms", "chargebacks", "deductions"):
        ap.add_argument(f"--{name}")
    ap.add_argument("--out", default="client-output")
    ap.add_argument("--final", action="store_true")
    args = ap.parse_args(argv)
    result = run(args.config, args.input, args.out, orders=args.orders, shipments=args.shipments,
                 fine_terms=args.fine_terms, chargebacks=args.chargebacks, deductions=args.deductions, final=args.final)
    if result["status"] == "blocked":
        print("Stopped: the data isn't ready. See:")
        print("\n".join(f"  {p}" for p in result["readiness_reports"]))
        return 3
    head, left_out = _headline({"amount": result["total"], **{k: result[k] for k in ("priced", "partly", "unpriced")}})
    print(f"{head}. {left_out}".strip())
    for q in result["questions"]:
        print(f"Question: {q}")
    print(f"report -> {result['report']}\ncsv    -> {result['csv']}\ndetail -> {result['detail_csv']}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
