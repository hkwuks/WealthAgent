import assert from 'node:assert/strict'
import test from 'node:test'
import { rolldown } from 'rolldown'

globalThis.window = { addEventListener() {}, removeEventListener() {} }
const elements = new Map()
globalThis.document = { getElementById: id => elements.get(id) || null }

const bundle = await rolldown({ input: 'src/goldTradingUI.ts', platform: 'node',
  plugins: [{ name: 'ignore-css', load(id) { if (id.endsWith('.css')) return { code: '', moduleType: 'js' } } }],
})
const output = await bundle.generate({ format: 'esm' })
await bundle.close()
const { GoldTradingUI, api, toast } = await import(`data:text/javascript;base64,${Buffer.from(
  `${output.output[0].code}\nexport { api, toast };`,
).toString('base64')}`)

function setup() {
  elements.clear()
  for (const id of ['ctp-badge', 'ctp-account', 'ctp-positions', 'ctp-orders', 'trading-mode-select']) {
    elements.set(id, {
      _text: '', _html: '', className: '',
      set textContent(value) { this._text = value; this._html = value },
      get textContent() { return this._text },
      set innerHTML(value) { this._html = value; this._text = '' },
      get innerHTML() { return this._html },
    })
  }
  return new GoldTradingUI()
}

const success = { success: true, data: { enabled: true, connected: true,
  account: { balance: 500, available: 400, margin: 100, pnl: 0 },
  positions: [{ symbol: 'au', direction: 'long', volume: 1, pnl: 0 }], orders: [] } }

test('an unavailable adapter keeps the selected mode and explains why data is missing', async () => {
  const ui = setup()
  api.getCtpData = async () => success
  await ui.loadCtpData()

  api.getCtpData = async () => ({ success: true, data: { enabled: true, connected: false,
    mode: 'openctp', status: null, message: '模拟柜台 SDK 缺失或无法加载',
    account: {}, positions: [], orders: [] } })
  await ui.loadCtpData()

  assert.equal(elements.get('trading-mode-select').value, 'openctp')
  assert.match(elements.get('ctp-badge').textContent, /SDK 缺失/)
  for (const id of ['ctp-account', 'ctp-positions', 'ctp-orders']) {
    assert.match(elements.get(id).textContent, /数据不可用/)
    assert.doesNotMatch(elements.get(id).innerHTML, /500|无持仓|无委托记录/)
  }

  api.getCtpData = async () => ({ ...success, data: { ...success.data, mode: 'openctp' } })
  await ui.loadCtpData()
  assert.match(elements.get('ctp-badge').textContent, /已连接/)
  assert.match(elements.get('ctp-account').innerHTML, /500/)
})

test('failed and invalid responses clear old data and a later success recovers', async () => {
  const ui = setup()
  api.getCtpData = async () => success
  await ui.loadCtpData()
  assert.match(elements.get('ctp-badge').textContent, /已连接/)
  assert.match(elements.get('ctp-account').innerHTML, /500/)

  for (const response of [() => Promise.reject(new Error('503')), async () => ({ success: false }),
    async () => ({ success: true, data: {} })]) {
    api.getCtpData = response
    await ui.loadCtpData()
    assert.match(elements.get('ctp-badge').textContent, /失败|不可用/)
    for (const id of ['ctp-account', 'ctp-positions', 'ctp-orders']) {
      assert.match(elements.get(id).textContent, /不可用/)
      assert.doesNotMatch(elements.get(id).innerHTML, /500|au/)
    }
  }
  api.getCtpData = async () => success
  await ui.loadCtpData()
  assert.match(elements.get('ctp-badge').textContent, /已连接/)
  assert.match(elements.get('ctp-account').innerHTML, /500/)
})

test('older responses cannot override the newest failure or success', async () => {
  const ui = setup()
  let resolveOld
  api.getCtpData = () => new Promise(resolve => { resolveOld = resolve })
  const old = ui.loadCtpData()
  api.getCtpData = async () => { throw new Error('503') }
  await ui.loadCtpData()
  resolveOld(success)
  await old
  assert.match(elements.get('ctp-badge').textContent, /失败|不可用/)

  let rejectOld
  api.getCtpData = () => new Promise((_, reject) => { rejectOld = reject })
  const olderFailure = ui.loadCtpData()
  api.getCtpData = async () => success
  await ui.loadCtpData()
  rejectOld(new Error('503'))
  await olderFailure
  assert.match(elements.get('ctp-badge').textContent, /已连接/)
})

test('reconciliation shows saved coverage while disconnected and clears rows on failure', async () => {
  const ui = setup()
  const summary = { textContent: '' }
  const list = {
    rows: [],
    replaceChildren() { this.rows = [] },
    append(node) { this.rows.push(node.textContent) },
  }
  elements.set('ctp-reconciliation-summary', summary)
  elements.set('ctp-reconciliation-days', list)
  globalThis.document.createElement = () => ({ textContent: '' })
  api.get = async () => ({ success: true, data: {
    mode: 'simnow', exchange_corrections_connected: false, days: [{
      trading_day: '20261211', status: 'needs_review', orders_awaiting_final_report: 0,
      orders_missing_reported_fills: 1, trades_unmatched: 0,
      trades_conflicting_or_incomplete: 0, settlement_statement: {},
    }],
  } })
  await ui.loadCtpReconciliation()
  assert.match(summary.textContent, /交易所撤销事件未接入/)
  assert.match(list.rows[0], /2026-12-11.*有记录待核对.*缺成交回报 1 笔.*已核验结算单回执/)

  let resolveOld
  const oldGet = api.get
  api.get = () => new Promise(resolve => { resolveOld = resolve })
  const old = ui.loadCtpReconciliation()
  api.get = async () => { throw new Error('无法读取柜台回报账本') }
  await ui.loadCtpReconciliation()
  resolveOld(await oldGet())
  await old
  assert.match(summary.textContent, /无法读取/)
  assert.deepEqual(list.rows, [])
})

test('periodic refresh waits for the current query instead of cancelling it', async () => {
  const ui = setup()
  const originalInterval = globalThis.setInterval
  const originalClear = globalThis.clearInterval
  const intervals = new Map()
  globalThis.setInterval = (callback, delay) => { intervals.set(delay, callback); return delay }
  globalThis.clearInterval = id => intervals.delete(id)
  globalThis.MutationObserver = class { observe() {} disconnect() {} }
  globalThis.localStorage = { getItem() { return null } }
  globalThis.document.body = {}
  for (const name of ['render', 'bindEvents', 'loadStrategies', 'loadMarketData',
    'loadStrategyComparison', 'loadSignals', 'loadRiskOverview', 'loadKlineData', 'loadCtpReconciliation']) {
    ui[name] = () => {}
  }
  let resolveQuery
  let count = 0
  api.getCtpData = () => { count++; return new Promise(resolve => { resolveQuery = resolve }) }
  try {
    elements.set('sig-auto-select', { value: '300' })
    ui.init({})
    assert.deepEqual([...intervals.keys()], [300000])
    ui.onActivated()
    ui.onActivated()
    assert.equal(intervals.size, 5)
    intervals.get(10000)()
    assert.equal(count, 1)
    resolveQuery(success)
    await new Promise(resolve => setImmediate(resolve))
    intervals.get(10000)()
    assert.equal(count, 2)
    resolveQuery(success)
    ui.onDeactivated()
    assert.deepEqual([...intervals.keys()], [300000])
    await new Promise(resolve => setImmediate(resolve))
    ui.onActivated()
    assert.equal(count, 3)
    assert.equal(intervals.size, 5)
    resolveQuery(success)
    ui.destroy()
    assert.equal(intervals.size, 0)
  } finally {
    globalThis.clearInterval = originalClear
    globalThis.setInterval = originalInterval
  }
})

test('manual and PPO previews never inherit scheduled execution or change its strategy', async () => {
  const ui = setup()
  const calls = []
  elements.set('sig-auto-select', { value: '300' })
  elements.set('sig-strategy-select', { value: 'trend_following' })
  const original = api.generateTradingSignal
  const originalError = toast.error
  try {
    toast.error = () => {}
    api.generateTradingSignal = async (...args) => { calls.push(args); return { success: false } }
    await ui.generateSignal()
    await ui.generateSignal(false, 'rl_ppo')
    await ui.generateSignal(true)
    assert.deepEqual(calls, [
      ['trend_following', 'AU0', false], ['rl_ppo', 'AU0', false], ['trend_following', 'AU0', true],
    ])
  } finally {
    api.generateTradingSignal = original
    toast.error = originalError
  }
})
