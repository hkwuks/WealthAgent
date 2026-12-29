import * as echarts from 'echarts'
import { request } from '../quantResearch/daily'
import { cash, percentage, statusLabels, type Catalog, type Result, type Track } from '../quantResearch/workbench'

type Account = Track & { results: Record<string, Result> }
const names: Record<string, string> = { '510300': '沪深 300 ETF', '511010': '国债 ETF', '518880': '黄金 ETF' }
const colors = ['#e2af62', '#67bfb6', '#8499db', '#9a91c1', '#86909e']

export class PortfolioOverview {
  private version = 0
  private chart?: echarts.ECharts
  private selected = ''
  private readonly observer = new ResizeObserver(() => this.chart?.resize())

  constructor(private root: HTMLElement, private open: (id: string, track: boolean) => void) {}

  hide() {
    this.version++
    this.observer.disconnect()
    this.chart?.dispose()
    this.chart = undefined
  }

  async load() {
    this.hide()
    const version = this.version
    this.root.innerHTML = '<p role="status" class="fq-note">正在读取跟踪账户…</p>'
    try {
      const catalog = await request<Catalog>('/workbench')
      if (version !== this.version) return
      if (!catalog.tracks.length) return this.welcome(catalog)
      const item = catalog.tracks.find(t => t.id === this.selected)
        ?? catalog.tracks.find(t => t.status !== 'stopped') ?? catalog.tracks[0]
      this.selected = item.id
      this.root.innerHTML = `<div class="fq-row fq-source">
        <label>场内纸面账户 <select aria-label="场内纸面账户"></select></label>
        <button type="button" class="btn btn-outline">查看模拟账本</button>
      </div><div data-snapshot role="status">正在读取账户快照…</div>`
      const select = this.root.querySelector('select')!
      for (const t of catalog.tracks) {
        select.add(new Option([t.label ?? t.strategy, t.after, t.status === 'stopped' ? '已停止' : ''].filter(Boolean).join(' · '), t.id))
      }
      select.value = item.id
      select.onchange = () => { this.selected = select.value; void this.load() }
      this.root.querySelector('button')!.onclick = () => this.open(item.id, true)
      const track = await request<Account>('/tracks/' + encodeURIComponent(item.id))
      if (version === this.version) this.snapshot(track)
    } catch (error) {
      if (version !== this.version) return
      const host = this.root.querySelector('[data-snapshot]') ?? this.root
      host.textContent = error instanceof Error ? error.message : '无法读取账户'
      const retry = document.createElement('button')
      retry.className = 'btn btn-outline'
      retry.textContent = '重新加载'
      retry.onclick = () => void this.load()
      host.append(' ', retry)
    }
  }

  private welcome(catalog: Catalog) {
    const presets = ['stock_bond_gold', 'hold_gold', 'cash_underweight']
      .flatMap(id => catalog.strategies.filter(row => row.id === id))
    if (!presets.length) throw new Error('未读取到组合预设')
    this.root.innerHTML = `
      <div class="fq-welcome">
        <section>
          <span class="fq-eyebrow">场内 ETF · 零投入模拟</span>
          <h2>创建第一个跟踪组合</h2>
          <p>当前没有场内跟踪账户。选择一个起点，调整配置并回测，再决定是否开启跟踪。</p>
          <div class="fq-choices" aria-label="组合预设"></div>
          <button type="button" class="btn btn-primary" data-create>配置组合 →</button>
        </section>
        <section class="fq-example">
          <h3>目标配置预览</h3>
          <div class="fq-allocation">
            <div class="fq-ring"><strong></strong><span>标的</span></div>
            <div class="fq-legend"></div>
          </div>
          <small>预设权重，不代表实际持仓或收益。</small>
        </section>
      </div>
      <ol class="fq-steps">
        <li><b>01</b><div>选择策略<small>内置规则或已保存版本</small></div></li>
        <li><b>02</b><div>配置组合<small>确认权重、现金与交易成本</small></div></li>
        <li><b>03</b><div>对照回测<small>比较费后收益与最大回撤</small></div></li>
        <li><b>04</b><div>开启跟踪<small>冻结规则，按交易日模拟</small></div></li>
      </ol>`
    const choices = this.root.querySelector<HTMLElement>('.fq-choices')!
    for (const preset of presets) {
      const button = document.createElement('button')
      button.type = 'button'
      button.textContent = preset.label
      choices.append(button)
      button.onclick = () => {
        for (const el of choices.children) el.setAttribute('aria-pressed', String(el === button))
        const assets = Object.entries(preset.weights).filter(([, w]) => w > 0)
        const ring = this.root.querySelector<HTMLElement>('.fq-ring')!
        ring.querySelector('strong')!.textContent = String(assets.length)
        const legend = this.root.querySelector('.fq-legend')!
        legend.replaceChildren()
        const remaining = 1 - assets.reduce((n, [, w]) => n + w, 0)
        if (remaining > 1e-8) assets.push(['现金', remaining])
        let start = 0
        const stops = assets.map(([code, weight], index) => {
          const row = document.createElement('div')
          row.className = 'fq-row'
          row.style.setProperty('--asset-color', colors[index])
          const label = document.createElement('span')
          label.textContent = names[code] ?? code
          const pct = document.createElement('strong')
          pct.textContent = Number((weight * 100).toFixed(2)) + '%'
          row.append(label, pct)
          legend.append(row)
          const segment = `${colors[index]} ${start}% ${start + weight * 100}%`
          start += weight * 100
          return segment
        })
        ring.style.background = 'conic-gradient(' + stops.join(',') + ')'
        this.root.querySelector<HTMLButtonElement>('[data-create]')!.onclick = () => this.open(preset.id, false)
      }
    }
    choices.querySelector('button')!.click()
  }

  private snapshot(track: Account) {
    const result = track.results[track.strategy]
    const host = this.root.querySelector<HTMLElement>('[data-snapshot]')!
    host.innerHTML = `<p class="fq-note"></p><dl class="fq-kpis"></dl>
      <div class="fq-summary"><section><h3>模拟资产走势 · 元</h3><div class="fq-curve"></div></section>
      <section><h3>待执行与风险</h3><div class="fq-alerts"></div></section></div>
      <section class="fq-positions"><h3>持仓与调仓</h3><div class="qr-workbench-table"><table>
        <thead><tr><th>证券</th><th>份额</th><th>当前仓位</th><th>信号目标</th><th>偏差（百分点）</th><th>预计调整（元）</th></tr></thead>
        <tbody></tbody></table></div><small>调整金额按当前估值估算，未扣交易成本、未取整，不是成交回报。正数表示增持。</small></section>`
    host.querySelector('.fq-note')!.textContent = [statusLabels[track.live_status] ?? track.live_status,
      track.last_day ? '数据截至 ' + track.last_day : '尚无交易日记录', '实际投入 0 元'].join(' · ')
    const recorded = result.curve.length > 0
    if (result.annual_return == null) host.querySelector('.fq-note')!.textContent += ' · 未满 252 个交易日不展示年化'
    for (const [title, value] of [['模拟资产（元）', cash(result.equity)],
      ['累计收益', recorded && result.net_return != null ? percentage(result.net_return) : '—'],
      ['年化收益', result.annual_return != null ? percentage(result.annual_return) : '—'],
      ['最大回撤', recorded ? percentage(result.max_drawdown) : '—']]) {
      const term = document.createElement('dt')
      const number = document.createElement('dd')
      term.textContent = title
      number.textContent = value
      const cell = document.createElement('div')
      cell.append(term, number)
      host.querySelector('dl')!.append(cell)
    }
    const box = host.querySelector<HTMLElement>('.fq-curve')!
    if (result.curve.length < 2) box.textContent = '至少需要两个交易日才能展示走势。'
    else {
      this.chart = echarts.init(box)
      this.observer.observe(box)
      const dates = result.curve.map(p => p.date)
      const series = Object.entries(track.results).map(([id, row]) => {
        const points = new Map(row.curve.map(p => [p.date, p.equity]))
        return { type: 'line', name: row.label ?? id, showSymbol: false, data: dates.map(d => points.get(d) ?? null) }
      })
      const color = getComputedStyle(box).color
      this.chart.setOption({ color: colors, tooltip: { trigger: 'axis', renderMode: 'richText' },
        grid: { top: 42, bottom: 26, left: 76, right: 30 }, legend: { type: 'scroll', textStyle: { color } },
        xAxis: { type: 'category', data: dates, axisLabel: { color, hideOverlap: true } },
        yAxis: { type: 'value', scale: true, axisLabel: { color }, splitLine: { lineStyle: { opacity: .15 } } }, series })
    }
    const pending = result.pending
    const alerts = [track.error, pending ? pending.signal + ' · 已生成目标仓位，尚未成交' : '暂无待执行信号',
      result.missing_signals?.length ? '缺少因子数据：' + result.missing_signals.join('、') : '',
      ...result.blocked.slice(-3).map(b => [b.day, b.symbol, statusLabels[b.reason] ?? b.reason].join(' · ')),
      track.corrections?.length ? '行情更正 ' + track.corrections.length + ' 次，详见模拟账本' : '',
      '收盘日线模拟 · 交易所撤销事件未接入']
    for (const text of alerts.filter(Boolean)) {
      const p = document.createElement('p')
      p.textContent = text!
      host.querySelector('.fq-alerts')!.append(p)
    }
    const body = host.querySelector('tbody')!
    const symbols = new Set([...Object.keys(result.positions ?? {}), ...Object.keys(pending?.weights ?? {})])
    for (const code of symbols) {
      const units = result.positions?.[code] ?? 0
      const current = units ? result.current_weights_pct?.[code] : 0
      const target = pending?.weights[code]
      const diff = target != null && current != null ? target * 100 - current : null
      const row = body.insertRow()
      for (const text of [code, String(units), current == null ? '—' : current.toFixed(2) + '%',
        target == null ? '—' : percentage(target), diff == null ? '—' : diff.toFixed(2),
        diff == null ? '—' : cash(diff * result.equity / 100)]) row.insertCell().textContent = text
    }
    if (!symbols.size) host.querySelector('.fq-positions')!.textContent = '当前没有持仓或待执行调仓。'
  }
}
