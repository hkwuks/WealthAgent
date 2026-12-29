import assert from 'node:assert/strict'
import test from 'node:test'
import { rolldown } from 'rolldown'

// Use the actual navigation controller, without starting market data or trading services.
const bundle = await rolldown({
  input: 'src/fundQuantUI.ts', platform: 'node',
  plugins: [{
    name: 'mock-quant-views',
    resolveId(id) {
      if (['./fundQuant/overview', './fundQuant/workspace.css', './fundQuant', './goldTradingUI', './quantResearch/workbench'].includes(id)) return id
    },
    load(id) {
      if (id.endsWith('.css')) return { code: '', moduleType: 'js' }
      if (id === './fundQuant/overview') return `export class PortfolioOverview {
        constructor(el, open) { el.open = open }
        load() {} hide() {}
      }`
      if (id === './fundQuant') return `export class FundQuantDashboard {
        init(el, open) { this.el = el; el.open = open }
        onActivated(key) { this.el.active = key } onDeactivated() { this.el.active = null } destroy() {}
      }`
      if (id === './goldTradingUI') return `export class GoldTradingUI {
        init(el) { this.el = el; el.mounts++ }
        onActivated() { this.el.active = true }
        onDeactivated() { this.el.active = false }
        destroy() {}
      }`
      if (id === './quantResearch/workbench') return `export class StrategyWorkbench {
        constructor(el, strategiesOnly) { this.el = el; el.mounts++; el.strategiesOnly = strategiesOnly }
        openPage(tracking, configure, id) { this.el.tracking = tracking; this.el.id = id }
      }`
    },
  }],
})
const { output } = await bundle.generate({ format: 'esm' })
await bundle.close()
const { FundQuantUI } = await import('data:text/javascript;base64,' + Buffer.from(output[0].code).toString('base64'))

test('views reuse the portfolio and isolate futures from the fund dashboard', () => {
  const panels = ['overview', 'portfolio listed', 'strategies analysis funds', 'futures']
    .map(quantPanel => ({ dataset: { quantPanel }, mounts: 0 }))
  const [overview, portfolio, funds, futures] = panels
  const tabs = ['overview', 'portfolio', 'strategies', 'trading', 'analysis']
    .map(quantView => ({ dataset: { quantView }, setAttribute() {} }))
  const desks = ['listed', 'funds', 'futures'].map(desk => ({ dataset: { desk }, setAttribute() {} }))
  const root = {
    classList: { add() {} },
    querySelectorAll: selector => ({
      '[data-quant-view]': tabs, '[data-desk]': desks,
      '[data-quant-view], [data-desk]': [...tabs, ...desks], '[data-quant-panel]': panels,
    })[selector],
    querySelector: selector => selector === '.fq-desks' ? {} :
      panels.find(panel => panel.dataset.quantPanel.split(' ').includes(selector.split('"')[1])),
  }
  const visible = () => panels.filter(p => !p.hidden)
  globalThis.localStorage = { getItem: () => null }
  const ui = new FundQuantUI()
  ui.init(root, () => assert.fail('application must not depend on research navigation'))
  ui.onActivated()
  assert.deepEqual(visible(), [overview])
  overview.open('hold_gold', false)
  assert.deepEqual(visible(), [portfolio])
  assert.equal(portfolio.id, 'hold_gold')
  assert.equal(portfolio.tracking, false)
  assert.equal(portfolio.strategiesOnly, true)
  tabs[2].onclick()
  assert.equal(funds.active, 'strategies')
  funds.open()
  assert.deepEqual(visible(), [portfolio])
  tabs[3].onclick()
  assert.equal(portfolio.tracking, true)
  desks[1].onclick()
  assert.equal(funds.active, 'funds')
  assert.equal(futures.mounts, 0)
  desks[2].onclick()
  assert.equal(funds.active, null)
  assert.deepEqual(visible(), [futures])
  assert.equal(futures.active, true)
  ui.onDeactivated()
  assert.equal(futures.active, false)
  ui.onActivated()
  assert.equal(futures.active, true)
  tabs[4].onclick()
  assert.equal(funds.active, 'analysis')
  assert.equal(futures.active, false)
  assert.equal(futures.mounts, 1)
  assert.equal(portfolio.mounts, 1)
  ui.destroy()
})
