import assert from 'node:assert/strict'
import test from 'node:test'
import { rolldown } from 'rolldown'

globalThis.window = { addEventListener() {} }
const elements = new Map()
globalThis.document = { getElementById: id => elements.get(id) || null }

const bundle = await rolldown({ input: 'src/goldTradingUI.ts', platform: 'node',
  plugins: [{ name: 'ignore-css', load(id) { if (id.endsWith('.css')) return { code: '', moduleType: 'js' } } }],
})
const output = await bundle.generate({ format: 'esm' })
await bundle.close()
const { GoldTradingUI, api } = await import(`data:text/javascript;base64,${Buffer.from(
  `${output.output[0].code}\nexport { api };`,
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

test('periodic refresh waits for the current query instead of cancelling it', async () => {
  const ui = setup()
  const originalInterval = globalThis.setInterval
  const intervals = new Map()
  globalThis.setInterval = (callback, delay) => { intervals.set(delay, callback); return 1 }
  globalThis.MutationObserver = class { observe() {} }
  globalThis.localStorage = { getItem() { return null } }
  globalThis.document.body = {}
  for (const name of ['render', 'bindEvents', 'loadStrategies', 'loadMarketData',
    'loadStrategyComparison', 'loadSignals', 'loadRiskOverview', 'restartSignalTimer']) {
    ui[name] = () => {}
  }
  let resolveQuery
  let count = 0
  api.getCtpData = () => { count++; return new Promise(resolve => { resolveQuery = resolve }) }
  try {
    ui.init({})
    intervals.get(10000)()
    assert.equal(count, 1)
    resolveQuery(success)
    await new Promise(resolve => setImmediate(resolve))
    intervals.get(10000)()
    assert.equal(count, 2)
    resolveQuery(success)
  } finally {
    globalThis.setInterval = originalInterval
  }
})
