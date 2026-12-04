const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const { runInNewContext } = require('node:vm');
const ts = require('typescript');

const filename = path.join(__dirname, '../src/marketDataUI.ts');
const script = ts.transpileModule(readFileSync(filename, 'utf8'), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText;

function element() {
  return {
    children: [],
    set innerHTML(value) {
      this.markup = value;
      this.children.length = 0;
    },
    appendChild(child) {
      this.children.push(child);
    },
  };
}

function setup(clock = { performance, setTimeout, clearTimeout }) {
  const stored = new Map();
  const api = {};
  const exports = {};
  const modules = {
    './api': { api },
    './storage': { StorageService: { loadMarketCacheTtl: () => 120000 } },
    './toast': { toast: { success() {} } },
  };
  runInNewContext(script, {
    exports,
    require: (name) => modules[name],
    document: { createElement: element },
    localStorage: {
      get length() { return stored.size; },
      getItem: (key) => stored.get(key),
      key: (index) => [...stored.keys()][index],
      removeItem: (key) => stored.delete(key),
      setItem: (key, value) => stored.set(key, value),
    },
    AbortController,
    ...clock,
  });
  return { api, stored, ui: exports.marketDataUI };
}

function quote(code, price = 100) {
  return { code, name: code, price, quote_date: '2026-12-03', quote_type: 'close', source: 'sina_close' };
}

const key = (code) => 'fund_val_market_' + code;
const entry = (data, age) => JSON.stringify({ data, ts: Date.now() - age, ttl: 120000 });

for (const method of ['getIndexBatchStream', 'getGlobalIndexBatchStream']) {
  test(method + ' renders cached quotes and settles each result independently', async () => {
    const { api, stored, ui } = setup();
    const codes = ['fresh', 'stale', 'updated', 'missing'];
    for (const code of codes.slice(0, 3)) {
      stored.set(key(code), entry(quote(code), code === 'fresh' ? 0 : 125000));
    }
    const original = stored.get(key('stale'));
    const container = element();
    let deliver;
    api[method] = (requested, callbacks, _signal, useCache) => {
      assert.deepEqual(Array.from(requested), codes.slice(1));
      assert.equal(useCache, true);
      return new Promise((resolve) => {
        deliver = (result) => result ? callbacks.onIndex(result) : resolve();
      });
    };

    const loading = ui.loadIndicesBatched(codes, Object.fromEntries(codes.map(code => [code, code])), container, method, false);
    const [fresh, stale, updated, missing] = container.children;
    assert.match(fresh.markup, /2026-12-03 收盘 · 新浪财经/);
    assert.equal(fresh.children.length, 0);
    assert.match(stale.children[0].textContent, /更新中/);
    deliver({ code: 'updated', success: true, data: quote('updated', 200) });
    assert.match(updated.markup, /200.00/);
    assert.equal(updated.children.length, 0);
    assert.match(stale.children[0].textContent, /更新中/);
    deliver({ code: 'stale', success: false });
    assert.match(stale.children[0].textContent, /更新失败/);
    assert.equal(stored.get(key('stale')), original);
    assert.equal(JSON.parse(stored.get(key('updated'))).data.price, 200);
    deliver();
    await loading;
    assert.equal(missing.children[0].textContent, '暂无可核验行情');
  });

  test(method + ' retries only the clicked timed-out card and restores its details on success', async () => {
    const { api, stored, ui } = setup();
    const previous = method === 'getGlobalIndexBatchStream';
    if (previous) stored.set(key('retry'), entry(quote('retry'), 125000));
    const container = element();
    const calls = [];
    let deliver;
    api[method] = (codes, callbacks, _signal, useCache) => {
      calls.push({ codes: Array.from(codes), useCache });
      if (useCache) {
        callbacks.onIndex({ code: 'retry', success: false, message: '本次查询超时' });
        callbacks.onIndex({ code: 'missing', success: false, message: '暂无可核验行情' });
        return Promise.resolve();
      }
      return new Promise(resolve => {
        deliver = (result) => {
          callbacks.onIndex({ code: 'retry', ...result });
          resolve();
        };
      });
    };
    await ui.loadIndicesBatched(
      ['retry', 'missing'], { retry: '可重试指数', missing: '缺源指数' }, container, method, false,
    );
    const [card, missing] = container.children;
    assert.equal(card.children[1].textContent, '重试');
    assert.equal(missing.children.length, 1);
    assert.ok(!missing.onclick);

    const firstRetry = card.onclick();
    assert.equal(card.onclick, null);
    assert.deepEqual(calls[1], { codes: ['retry'], useCache: false });
    if (previous) {
      assert.match(card.markup, /100.00/);
      assert.match(card.children[0].textContent, /更新中/);
    } else {
      assert.match(card.markup, /加载中/);
    }
    deliver({ success: false, message: '本次查询超时' });
    await firstRetry;
    assert.equal(card.children[1].textContent, '重试');

    const secondRetry = card.onclick();
    deliver({ success: true, data: quote('retry', 200) });
    await secondRetry;
    assert.deepEqual(calls[2], { codes: ['retry'], useCache: false });
    assert.match(card.markup, /200.00/);
    assert.equal(JSON.parse(stored.get(key('retry'))).data.price, 200);
    assert.equal(card.children.length, 0);
    let details;
    ui.showMarketDetails = (data) => { details = data; };
    card.onclick();
    assert.equal(details.price, 200);
    assert.equal(calls.length, 3);
    assert.equal(missing.children[0].textContent, '暂无可核验行情');
  });
}

test('manual refresh bypasses backend cache and preserves valid quotes on stream failure', async () => {
  const { api, stored, ui } = setup();
  const original = entry(quote('valid'), 0);
  stored.set(key('valid'), original);
  stored.set(key('estimate'), entry({ ...quote('estimate'), source: 'chinabond_estimate' }, 0));
  const container = element();
  ui.supportedIndices = { domestic: { valid: 'Valid', estimate: 'Estimate' } };
  ui.container = { querySelector: (selector) => selector === '#domestic-indices' ? container : null };
  let requested;
  let usedCache;
  api.getIndexBatchStream = async (codes, _callbacks, _signal, useCache) => {
    requested = Array.from(codes);
    usedCache = useCache;
    throw new Error('synthetic network failure');
  };
  await ui.handleRefresh();
  assert.deepEqual(requested, ['valid', 'estimate']);
  assert.equal(usedCache, false);
  assert.match(container.children[0].markup, /2026-12-03/);
  assert.match(container.children[0].children[0].textContent, /更新失败/);
  assert.equal(container.children[1].children[0].textContent, '行情获取失败');
  assert.equal(stored.get(key('valid')), original);
});

test('a stalled browser stream marks remaining cards at the deadline and aborts the request', async () => {
  let expire;
  const clock = {
    performance: { now: () => 0 },
    setTimeout(callback, delay) {
      assert.equal(delay, 10000);
      expire = callback;
      return 1;
    },
    clearTimeout() {},
  };
  const { api, stored, ui } = setup(clock);
  const original = entry(quote('stale'), 125000);
  stored.set(key('stale'), original);
  const container = element();
  let signal;
  let deliver;
  api.getGlobalIndexBatchStream = (_codes, callbacks, requestSignal) => {
    signal = requestSignal;
    deliver = callbacks.onIndex;
    return new Promise((_, reject) => {
      signal.addEventListener('abort', () => reject(new Error('synthetic timeout')), { once: true });
    });
  };
  const codes = ['stale', 'unreturned', 'miss', 'serverTimeout'];
  const loading = ui.loadIndicesBatched(codes, {}, container, 'getGlobalIndexBatchStream', false);
  deliver({ code: 'miss', success: false, message: '暂无可核验行情' });
  deliver({ code: 'serverTimeout', success: false, message: '本次查询超时' });
  expire();
  await loading;
  assert.equal(signal.aborted, true);
  assert.deepEqual(container.children.map(card => card.children[0].textContent), [
    '更新超时 · 上次有效报价', '本次查询超时', '暂无可核验行情', '本次查询超时',
  ]);
  deliver({ code: 'stale', success: true, data: quote('stale', 200) });
  assert.equal(stored.get(key('stale')), original);
});

test('loading the index catalog consumes part of the same browser deadline', async () => {
  let now = 0;
  let quoteBudget;
  const clock = {
    performance: { now: () => now },
    setTimeout(_callback, delay) { quoteBudget = delay; },
    clearTimeout() {},
  };
  const { api, ui } = setup(clock);
  const container = element();
  ui.container = { querySelector: (selector) => selector === '#domestic-indices' ? container : null };
  api.getSupportedIndices = async (timeout) => {
    assert.equal(timeout, 10000);
    now = 6000;
    return { success: true, data: { domestic: { index: '测试指数' } } };
  };
  api.getIndexBatchStream = async () => {};
  await ui.loadSupportedIndices();
  assert.equal(quoteBudget, 4000);
});

test('cashflow card discards an earlier A50 quote after correcting the mapping', async () => {
  const { api, stored, ui } = setup();
  stored.set(key('ftse_cashflow'), entry({ ...quote('^FTAI'), name: '富时中国 A50' }, 0));
  const container = element();
  let requested;
  api.getIndexBatchStream = async (codes, callbacks) => {
    requested = Array.from(codes);
    callbacks.onIndex({ code: 'ftse_cashflow', success: false, message: '暂无可核验行情' });
  };
  await ui.loadIndicesBatched(['ftse_cashflow'], { ftse_cashflow: '自由现金流指数' }, container, 'getIndexBatchStream', false);
  assert.deepEqual(requested, ['ftse_cashflow']);
  assert.equal(stored.has(key('ftse_cashflow')), false);
  assert.equal(container.children[0].children[0].textContent, '暂无可核验行情');
});
