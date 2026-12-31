# Short-Ship Cost: Client Data Input Specification

Short-Ship Cost adds up what a client's short shipments cost, in four parts:
forgone sales, compliance fines, chargebacks and deductions. Send what you have.
A cost with no file behind it reads "Not priced" and names the missing file. It
is never a zero and never a guess.

Column names are mapped in `engagement.yml`, so the files can keep their own
headers. Nothing a client sends is committed: files go in `client-data/`,
results in `client-output/`, and both are ignored by git.

## Which file prices which cost

| Cost | Needs | Usual source |
|---|---|---|
| Forgone sales | orders and shipments, with a price | order export, shipment file, price list |
| Forgone sales at margin | the same, with `unit_margin` or `unit_cost` | cost file |
| Compliance fines | orders, shipments and fine terms | the retailer's routing or compliance guide |
| Chargebacks | the chargeback list with reasons | retailer portal or accounts receivable |
| Deductions | the deduction list with reasons | remittance advices or accounts receivable |

## Orders and shipments, in one file (`--input`)

One row per item on an order. `line_id` is needed when there is no `order_id`.
Without it, an order line listed twice is asked about and not priced, because it
could be two lines or one line shipped in parts.

| Column | Type | Used for |
|---|---|---|
| `line_id` | identifier, unique | the line key |
| `order_id` | identifier | fines charged by the order; sharing a deduction over its items |
| `retailer` | text, **required** | every figure by retailer, printed as written |
| `sku` | identifier, **required** | every figure by item |
| `ship_date` | date | the window and the month |
| `units_ordered`, `units_shipped` | number, 0 or more | units short and the fill rate |
| `unit_price` | number, 0 or more | wholesale value |
| `unit_margin` or `unit_cost` | number, 0 or more | margin value; cost is also needed for fines on cost of goods |
| `case_size` | number | quantities in cases; fines by the case |

## Orders and shipments, in two files (`--orders`, `--shipments`)

The same columns, split. Orders need `order_id`, `retailer` and `sku`. Shipments
need `order_id` and `sku`, and carry `ship_date` and `units_shipped`. Several
shipments of one line are added up. An order line with no shipment is listed as a
question to settle and is not priced as shipped zero.

## Fine terms (`--fine-terms`, optional)

One row per retailer: `retailer`, `fine_basis`, `fine_rate`, `fill_target`.

| `fine_basis` | What is charged | `fine_rate` | `fill_target` |
|---|---|---|---|
| `short_cases_wholesale` | a share of the wholesale price of each short case | 0.03 for 3% | not used |
| `flat` | one fee for each order shipped short | dollars | not used |
| `po_cogs` | a share of the whole order's cost of goods | 0.02 for 2% | 0.95 for 95% |
| `shorted_value` | a share of the value not shipped | 0.03 for 3% | 0.95 for 95% |

## Chargebacks and deductions (`--chargebacks`, `--deductions`, optional)

`retailer`, `reason` and `amount` are required. `date`, `sku` and `order_id` are
used when present. An amount with neither shows as "Not tied to an item".

The config says which codes mean shipped short. Without it, only the code
`short_ship` is recognized, and a file that never uses it is left unpriced with
its codes listed.

## What the config has to say

```yaml
client: {name: Your Brand}
engagement: {id: YB-2026-08}
as_of_date: 2026-06-30
basis:
  forgone_basis: revenue      # required: revenue (wholesale price) or margin
quantities_in: cases          # units (the default) or cases
prices_per: case              # unit or case; required when quantities are in cases
short_ship_reasons:
  deductions: ["SHORTAGE"]
columns:
  order_id: "PO Number"
  units_ordered: "Cases Ordered"
  sku: ["Item #", "SKU"]      # a list, when the files use different headers
```

The basis is printed next to the forgone figure, so wholesale value can't be read
as margin.

## When it stops

The run stops with a Data Readiness Report when a required column is missing,
when a column that is there can't be read, or when none of the four costs can be
priced. A missing optional file never stops it. A blank cell leaves only that
retailer's cost unpriced or part priced, and the report marks it "(part)".
