import assert from 'node:assert/strict'
import test from 'node:test'
import { rolldown } from 'rolldown'

// Use the actual navigation controller, without starting market data or trading services.
const bundle = await rolldown({
  input: 'src/fundQuantUI.ts', platform: 'node',
  plugins: [{
    name: 'mock-quant-views',
    resolveId(id) {
      if (['./fundQuant', './goldTradingUI', './quantResearch/workbench'].includes(id)) return id
    },
    load(id) {
      if (id === './fundQuant') return `export class FundQuantDashboard {
        init(el, open) { el.open = open }
        onActivated() {} onDeactivated() {} destroy() {}
      }`
      if (id === './goldTradingUI') return `export class GoldTradingUI {
        init(el) { this.el = el; el.mounts++ }
        onActivated() { this.el.active = true }
        onDeactivated() { this.el.active = false }
        destroy() {}
      }`
      if (id === './quantResearch/workbench') return `export class StrategyWorkbench {
        constructor(el, strategiesOnly) { el.mounts++; el.strategiesOnly = strategiesOnly }
        load() {}
      }`
    },
  }],
})
const { output } = await bundle.generate({ format: 'esm' })
await bundle.close()
const { FundQuantUI } = await import('data:text/javascript;base64,' + Buffer.from(output[0].code).toString('base64'))

test('dashboard shortcuts share the portfolio; futures are isolated and only mounted once', () => {
  const views = ['funds', 'portfolio', 'futures']
  const panels = views.map(quantPanel => ({ dataset: { quantPanel }, mounts: 0 }))
  const tabs = views.map(quantView => ({
    dataset: { quantView }, classList: { toggle() {} }, focus() {}, setAttribute() {},
  }))
  const [funds, portfolio, futures] = panels
  const root = {
    classList: { add() {} },
    querySelectorAll: selector => selector === '[data-quant-view]' ? tabs : panels,
    querySelector: selector => ({
      '#fq-funds': funds, '#fq-futures': futures, '[data-listed-workbench]': portfolio,
      '[data-quant-view="portfolio"]': tabs[1],
    })[selector],
  }
  globalThis.localStorage = { getItem: () => null }
  const ui = new FundQuantUI()
  ui.init(root, () => assert.fail('application should not require research navigation'))
  ui.onActivated()
  assert.deepEqual(panels.map(p => p.hidden), [false, true, true])
  funds.open()
  assert.deepEqual(panels.map(p => p.hidden), [true, false, true])
  assert.equal(portfolio.strategiesOnly, true)
  assert.equal(futures.mounts, 0)
  tabs[2].onclick()
  assert.equal(futures.active, true)
  ui.onDeactivated()
  assert.equal(futures.active, false)
  ui.onActivated()
  assert.equal(futures.active, true)
  tabs[1].onclick()
  assert.equal(futures.active, false)
  assert.equal(futures.mounts, 1)
  assert.equal(portfolio.mounts, 1)
  ui.destroy()
})
