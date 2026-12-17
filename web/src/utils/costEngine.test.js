/**
 * Parameter-panel scaling: the headline, the monthly chart and the retailer
 * drilldown must agree when one channel's fine rate changes (2026-09-23 audit,
 * critical finding).
 */

import { describe, test, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  getRatios,
  scaleCostByRetailer,
  scaleCostByMonth,
  scaleCostBySku,
  scaleBufferScenarios,
  summaryFromMonthly,
} from './costEngine.js'

const __dirname = dirname(fileURLToPath(import.meta.url))
const DATA_DIR = resolve(__dirname, '..', '..', 'public', 'data')
const load = (f) => JSON.parse(readFileSync(resolve(DATA_DIR, f), 'utf-8'))

const meta = load('meta.json')
const costByRetailer = load('cost_by_retailer.json')
const costByMonth = load('cost_by_month.json')
const costBySku = load('cost_by_sku.json')
const costSummary = load('cost_summary.json')
const buffer = load('buffer_scenarios.json')

const baseline = Object.fromEntries(
  Object.entries(meta.cost_parameters).map(([k, v]) => [k, v.value]),
)

const sumFines = (rows) =>
  rows
    .filter((r) => r.dimension === 'compliance_fines')
    .reduce((s, r) => s + r.cost, 0)

function run(params) {
  const ratios = getRatios(params, baseline, costByRetailer)
  const byRetailer = scaleCostByRetailer(costByRetailer, ratios)
  const byMonth = scaleCostByMonth(costByMonth, ratios)
  const summary = summaryFromMonthly(costSummary, byMonth)
  return { ratios, byRetailer, byMonth, summary }
}

const headlineFines = (summary) =>
  summary.find((r) => r.dimension === 'compliance_fines').total_cost

describe('costEngine fine scaling', () => {
  test('baseline parameters leave every view unchanged', () => {
    const { byRetailer, summary } = run(baseline)
    expect(sumFines(byRetailer)).toBeCloseTo(sumFines(costByRetailer), 6)
    expect(headlineFines(summary)).toBeCloseTo(
      headlineFines(costSummary),
      0,
    )
  })

  test('zeroing the largest channel moves headline and drilldown together', () => {
    const params = { ...baseline, fine_costco: 0 }
    const { byRetailer, summary } = run(params)
    const drilldown = sumFines(byRetailer)
    const expected = sumFines(
      costByRetailer.filter((r) => r.retailer !== 'Costco'),
    )
    expect(drilldown).toBeCloseTo(expected, 6)
    // Month rows are rounded to cents upstream, so allow a dollar.
    expect(Math.abs(headlineFines(summary) - drilldown)).toBeLessThan(1)
  })

  test('doubling one channel adds exactly that channel fines', () => {
    const params = { ...baseline, fine_kroger: baseline.fine_kroger * 2 }
    const { summary } = run(params)
    const kroger = sumFines(
      costByRetailer.filter((r) => r.retailer === 'Kroger'),
    )
    expect(
      Math.abs(headlineFines(summary) - (headlineFines(costSummary) + kroger)),
    ).toBeLessThan(1)
  })

  test('each month scales by its own channel mix', () => {
    const params = { ...baseline, fine_costco: 0 }
    const { byMonth } = run(params)
    const month = costByMonth.find((r) => r.dimension === 'compliance_fines').month
    const want = costByRetailer
      .filter(
        (r) =>
          r.dimension === 'compliance_fines' &&
          r.month === month &&
          r.retailer !== 'Costco',
      )
      .reduce((s, r) => s + r.cost, 0)
    const got = byMonth.find(
      (r) => r.dimension === 'compliance_fines' && r.month === month,
    ).cost
    expect(Math.abs(got - want)).toBeLessThan(0.05)
  })

  test('SKU and buffer views use the fine-weighted portfolio ratio', () => {
    const params = { ...baseline, fine_costco: 0 }
    const { ratios } = run(params)
    const p = ratios.compliance_fines_portfolio
    const costcoShare =
      sumFines(costByRetailer.filter((r) => r.retailer === 'Costco')) /
      sumFines(costByRetailer)
    expect(p).toBeCloseTo(1 - costcoShare, 9)

    const sku = scaleCostBySku(costBySku, ratios)[0]
    expect(sku.by_dimension.compliance_fines).toBeCloseTo(
      costBySku[0].by_dimension.compliance_fines * p,
      6,
    )
    const scen = scaleBufferScenarios(buffer.scenarios, ratios)[0]
    expect(scen.by_dimension.compliance_fines.original).toBeCloseTo(
      buffer.scenarios[0].by_dimension.compliance_fines.original * p,
      6,
    )
    // Non-fine dimensions never scale.
    expect(scen.by_dimension.forgone_revenue.original).toBe(
      buffer.scenarios[0].by_dimension.forgone_revenue.original,
    )
  })

  test('time-filtered SKU fines match the monthly chart for the same window', () => {
    const params = { ...baseline, fine_costco: 0 }
    const { ratios, byMonth } = run(params)
    const months = [...new Set(costByMonth.map((r) => r.month))].sort()
    const window = new Set(months.slice(0, 6))
    const chart = byMonth
      .filter((r) => r.dimension === 'compliance_fines' && window.has(r.month))
      .reduce((s, r) => s + r.cost, 0)
    const skus = scaleCostBySku(costBySku, ratios)
    let skuSum = 0
    for (const row of skus) {
      for (const m of row.by_month) {
        if (window.has(m.month)) skuSum += m.compliance_fines ?? 0
      }
    }
    expect(chart).toBeGreaterThan(0)
    // SKU month cells are rounded to cents upstream.
    expect(Math.abs(skuSum - chart)).toBeLessThan(5)
  })

  test('fixture data still has the channels these tests lean on', () => {
    const fines = (name) =>
      sumFines(costByRetailer.filter((r) => r.retailer === name))
    expect(fines('Costco')).toBeGreaterThan(0)
    expect(fines('Kroger')).toBeGreaterThan(0)
    expect(baseline.fine_kroger).toBeGreaterThan(0)
    expect(costBySku[0].by_dimension.compliance_fines).toBeGreaterThan(0)
    expect(
      buffer.scenarios[0].by_dimension.compliance_fines.original,
    ).toBeGreaterThan(0)
  })

  test('getRatios refuses to run without cost_by_retailer', () => {
    expect(() => getRatios(baseline, baseline)).toThrow(TypeError)
  })

  test('months with no baseline fines fall back to the portfolio ratio', () => {
    const base = { fine_walmart: 1, fine_costco: 1 }
    const params = { fine_walmart: 0, fine_costco: 1 }
    const rows = [
      { retailer: 'Walmart', dimension: 'compliance_fines', month: '2024-01', cost: 30 },
      { retailer: 'Costco', dimension: 'compliance_fines', month: '2024-01', cost: 10 },
      { retailer: 'Walmart', dimension: 'compliance_fines', month: '2024-02', cost: 0 },
    ]
    const ratios = getRatios(params, base, rows)
    expect(ratios.compliance_fines_portfolio).toBeCloseTo(0.25, 12)
    expect(ratios.compliance_fines_by_month['2024-01']).toBeCloseTo(0.25, 12)
    expect(ratios.compliance_fines_by_month['2024-02']).toBeCloseTo(0.25, 12)
    const scaled = scaleCostByMonth(
      [{ month: '2024-03', dimension: 'compliance_fines', cost: 100 }],
      ratios,
    )
    // A month absent from cost_by_retailer uses the portfolio ratio too.
    expect(scaled[0].cost).toBeCloseTo(25, 12)
  })
})
