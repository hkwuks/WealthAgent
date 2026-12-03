import { request } from './daily'

type Choice = { id: string; label: string }
type Preset = Choice & { weights: Record<string, number>; volatility_days: number; target_volatility: number }
type Method = Choice & { mode: 'daily' | 'archive' | 'requires_data'; missing: string[] }
type Track = { id: string; strategy: string; status: string; live_status: string; last_day?: string; error?: string }
type Result = {
  label?: string; equity: number; max_drawdown: number; cost: number; difference?: number
  fills: Array<{ day: string; signal: string; symbol: string; side: string; quantity: number; price: number; cost: number }>
  blocked: Array<{ day: string; symbol: string; reason: string }>
  curve: Array<{ date: string; equity: number }>
}
type Report = {
  id: string; kind: 'portfolio' | 'method'; start?: string; end?: string; strategy?: string
  results?: Record<string, Result>; stress?: Record<string, Result>; result?: Record<string, unknown>
  annual?: Array<{ year: number; sessions: number; results: Record<string, Result> }>
  coverage?: Record<string, { first: string; last: string; source: string; action_days: number }>
}
type Catalog = {
  strategies: Preset[]
  methods: Method[]
  reports: Array<Choice & { kind: Report['kind'] }>
  tracks: Track[]
}

const cash = (value: number) => value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
const percentage = (value: number) => `${(100 * value).toFixed(2)}%`
const statusLabels: Record<string, string> = {
  waiting_for_market: '等待新交易日', waiting_for_data: '等待行情', updated: '已更新',
  stopped: '已停止', missing_bar: '缺行情', suspended: '停牌', zero_volume: '当日无成交',
  price_limit_or_guard: '触及限价或价格保护', cash_or_lot: '可用现金或整手不足',
}

export class StrategyWorkbench {
  private catalog?: Catalog
  private busy = false
  private report?: Report
  private readonly form: HTMLFormElement
  private readonly select: HTMLSelectElement
  private readonly reports: HTMLSelectElement
  private readonly tracks: HTMLSelectElement
  private readonly status: HTMLElement
  private readonly result: HTMLElement
  private readonly setup: HTMLElement

  constructor(private readonly root: HTMLElement, private readonly strategiesOnly = false) {
    root.innerHTML = `
      <div class="qr-card">
        <form class="qr-form qr-workbench-form">
          <label>${strategiesOnly ? '场内组合策略' : '策略或研究'}<select name="choice" required></select></label>
          <label data-window>开始<input name="start" type="date" value="2021-01-04"></label>
          <label data-window>结束<input name="end" type="date" value="${new Date().toISOString().slice(0, 10)}"></label>
          <label data-window>名义本金（元）<input name="initial" type="number" min="1000" max="10000000" value="50000" required></label>
          <label data-fee>标的与权重（%）<input name="weights" pattern="[0-9=.,， ]+" placeholder="510300=60,511010=30,518880=10"></label>
          <label data-fee>佣金率<input name="commission" type="number" min="0" max=".02" step=".0001" value=".0003"></label>
          <label data-fee>最低佣金（元）<input name="minimum_fee" type="number" min="0" max="100" step=".01" value="5"></label>
          <label data-fee>单边滑点<input name="slippage" type="number" min="0" max=".05" step=".0001" value=".0001"></label>
          <label data-fee>对照策略<select name="benchmark"></select></label>
          <label data-vol hidden>波动窗口（日）<input name="volatility_days" type="number" min="2" max="252"></label>
          <label data-vol hidden>目标年化波动（%）<input name="target_volatility" type="number" min="1" max="100" step=".1"></label>
          <label data-symbols hidden>证券（用逗号分隔）<input name="symbols" value="510300,510500,515450,512800,600036,600519"></label>
          <button type="submit" class="btn btn-primary">${strategiesOnly ? '运行回测' : '运行研究'}</button>
        </form>
        <p class="qr-description" data-setup></p>
        <div class="qr-workbench-row qr-form">
          <label>历史报告<select data-reports></select></label>
          <label>纸面账户<select data-tracks></select></label>
          <button type="button" class="btn btn-outline" data-update disabled>更新</button>
          <button type="button" class="btn btn-outline" data-stop disabled>停止</button>
          <button type="button" class="btn btn-outline" data-start disabled>开启零投入跟踪</button>
        </div>
        <p class="qr-status" role="status"></p>
        <div data-result></div>
      </div>`
    this.form = root.querySelector('form')!
    this.select = this.form.elements.namedItem('choice') as HTMLSelectElement
    this.reports = root.querySelector('[data-reports]')!
    this.tracks = root.querySelector('[data-tracks]')!
    this.setup = root.querySelector('[data-setup]')!
    this.status = root.querySelector('[role=status]')!
    this.result = root.querySelector('[data-result]')!
    this.select.onchange = () => this.configure()
    this.reports.onchange = () => {
      const id = this.reports.value
      if (id) void this.perform(async () => this.show(await request<Report>(`/reports/${id}`)))
    }
    this.tracks.onchange = () => {
      const id = this.tracks.value
      if (id) void this.perform(async () => this.showTrack(await request<Track & { results: Record<string, Result> }>(`/tracks/${id}`)))
      else this.buttons()
    }
    this.form.onsubmit = event => { event.preventDefault(); void this.perform(() => this.run()) }
    this.button('start').onclick = () => void this.perform(async () => {
      const item = await request<Track>('/tracks', { report_id: this.report!.id })
      await this.load()
      this.tracks.value = item.id
      this.buttons()
      this.status.textContent = '已冻结策略和费用。实际投入 0 元。'
    })
    for (const action of ['update', 'stop']) this.button(action).onclick = () => void this.perform(async () => {
      const id = this.tracks.value
      await request(`/tracks/${id}/${action === 'update' ? 'run' : 'stop'}`, {})
      await this.load()
      this.showTrack(await request<Track & { results: Record<string, Result> }>(`/tracks/${id}`))
    })
  }

  private button(name: string): HTMLButtonElement { return this.root.querySelector(`[data-${name}]`)! }

  async load(): Promise<void> {
    try {
      const old = this.select.value
      this.catalog = await request<Catalog>('/workbench')
      this.select.replaceChildren()
      const groups = [
        ['引擎策略', 's', this.catalog.strategies],
        ['研究方法', 'm', this.strategiesOnly ? [] : this.catalog.methods],
      ] as const
      for (const [title, prefix, items] of groups) {
        if (!items.length) continue
        const group = document.createElement('optgroup')
        group.label = title
        for (const item of items) group.append(new Option(item.label, `${prefix}:${item.id}`))
        this.select.append(group)
      }
      this.select.value = old || 's:dividend_low_vol'
      this.options(this.reports, '选择历史报告', this.catalog.reports.filter(
        report => !this.strategiesOnly || report.kind === 'portfolio',
      ))
      this.options(this.tracks, '选择纸面账户', this.catalog.tracks.map(item => ({
        id: item.id, label: this.catalog?.strategies.find(row => row.id === item.strategy)?.label ?? item.strategy,
      })))
      this.options(this.form.elements.namedItem('benchmark') as HTMLSelectElement, '使用预设对照', this.catalog.strategies)
      if (!old) this.configure()
      this.buttons()
    } catch (error) {
      this.status.textContent = error instanceof Error ? error.message : String(error)
    }
  }

  private options(select: HTMLSelectElement, label: string, items: Choice[]): void {
    const previous = select.value
    select.replaceChildren(new Option(label, ''), ...items.map(item => new Option(item.label, item.id)))
    if (items.some(item => item.id === previous)) select.value = previous
  }

  private configure(): void {
    const [, id] = this.select.value.split(':')
    const preset = this.catalog?.strategies.find(item => item.id === id)
    const method = this.catalog?.methods.find(item => item.id === id)
    for (const label of this.form.querySelectorAll<HTMLElement>('[data-fee]')) label.hidden = !preset
    for (const label of this.form.querySelectorAll<HTMLElement>('[data-vol]')) label.hidden = !preset?.volatility_days
    const configurable = !method || method.mode === 'daily' || ['share_classes', 'active_funds', 'cash_flow_styles'].includes(id)
    for (const label of this.form.querySelectorAll<HTMLElement>('[data-window]')) label.hidden = !configurable
    const weights = this.form.elements.namedItem('weights') as HTMLInputElement
    weights.value = ''
    weights.disabled = !preset
    this.form.querySelector<HTMLElement>('[data-symbols]')!.hidden = method?.mode !== 'daily'
    if (preset?.volatility_days) {
      ;(this.form.elements.namedItem('volatility_days') as HTMLInputElement).value = String(preset.volatility_days)
      ;(this.form.elements.namedItem('target_volatility') as HTMLInputElement).value = String(preset.target_volatility * 100)
    }
    this.setup.textContent = preset
      ? Object.entries(preset.weights).map(([code, weight]) => `${code} ${percentage(weight)}`).join(' · ')
      : method?.missing.length ? `缺少数据：${method.missing.join('、')}`
      : method?.mode === 'archive' ? '使用本机已核验的公开研究样本。' : ''
    this.buttons()
  }

  private buttons(): void {
    const id = this.select.value.slice(2)
    const method = this.catalog?.methods.find(item => item.id === id)
    const track = this.catalog?.tracks.find(item => item.id === this.tracks.value)
    this.form.querySelector<HTMLButtonElement>('[type=submit]')!.disabled =
      this.busy || !this.catalog || !id || !!method?.missing.length
    this.button('start').disabled = this.busy || this.report?.kind !== 'portfolio'
    for (const action of ['update', 'stop']) this.button(action).disabled = this.busy || !track || track.status === 'stopped'
  }

  private async perform(work: () => Promise<void>): Promise<void> {
    if (this.busy) return
    this.busy = true
    this.buttons()
    this.status.textContent = '正在计算…'
    try { await work() } catch (error) {
      this.status.textContent = error instanceof Error ? error.message : String(error)
    } finally {
      this.busy = false
      this.buttons()
    }
  }

  private async run(): Promise<void> {
    const [mode, id] = this.select.value.split(':')
    const fields = new FormData(this.form)
    const useWindow = !this.form.querySelector<HTMLElement>('[data-window]')!.hidden
    const payload: Record<string, unknown> = useWindow ? Object.fromEntries(
      ['start', 'end'].filter(key => fields.get(key)).map(key => [key, fields.get(key)]),
    ) : {}
    if (useWindow) payload.initial = Number(fields.get('initial'))
    if (mode === 's') {
      for (const key of ['commission', 'minimum_fee', 'slippage']) payload[key] = Number(fields.get(key))
      if (fields.get('benchmark')) payload.benchmarks = [fields.get('benchmark')]
      const preset = this.catalog!.strategies.find(row => row.id === id)!
      const parameters: Record<string, unknown> = {}
      if (preset.volatility_days) {
        parameters.volatility_days = Number(fields.get('volatility_days'))
        parameters.target_volatility = Number(fields.get('target_volatility')) / 100
      }
      const weights = String(fields.get('weights') ?? '').trim()
      if (weights) {
        const entries = weights.split(/[,，]/).map(x => x.trim().split('='))
        if (entries.some(([code, weight, ...rest]) => !/^\d{6}$/.test(code) || !weight || rest.length
          || !Number.isFinite(Number(weight))) || new Set(entries.map(entry => entry[0])).size !== entries.length) {
          throw new Error('权重格式示例：510300=60,511010=30,518880=10')
        }
        parameters.weights = Object.fromEntries(entries.map(([code, weight]) => [code, Number(weight) / 100]))
      }
      payload.parameters = parameters
    } else if (this.catalog!.methods.find(row => row.id === id)?.mode === 'daily') {
      payload.symbols = String(fields.get('symbols')).split(/[\s,，]+/).filter(Boolean)
    }
    const report = await request<Report>(`/workbench/${mode === 's' ? 'strategies' : 'methods'}/${id}`, payload)
    this.show(report)
    await this.load()
    this.reports.value = report.id
  }

  private show(report: Report): void {
    this.report = report
    this.result.replaceChildren()
    this.status.textContent = report.results ? `${report.start} 至 ${report.end} · 费后结果` : '研究已完成，报告已保存。'
    if (report.results) {
      this.addResults(report.results, '常规费率')
      if (report.stress) this.addResults(report.stress, '费用翻倍')
      const strategy = report.results[report.strategy!]
      this.details('逐日权益', strategy.curve.map(row => [row.date, cash(row.equity)]), ['日期', '费后权益'])
      this.details('模拟成交', strategy.fills.map(row => [row.day, row.signal, row.symbol, row.side === 'buy' ? '买' : '卖',
        String(row.quantity), row.price.toFixed(4), cash(row.cost)]), ['交易日', '信号日', '证券', '方向', '份额', '成交价', '佣金'])
      this.details('未成交记录', strategy.blocked.map(row => [
        row.day, row.symbol, statusLabels[row.reason] ?? row.reason,
      ]), ['交易日', '证券', '原因'])
      this.details('分年费后结果', (report.annual ?? []).flatMap(row => Object.entries(row.results).map(([key, value]) => [
        String(row.year), String(row.sessions), report.results?.[key]?.label ?? key, cash(value.equity), percentage(value.max_drawdown),
      ])), ['年份', '交易日数', '策略', '费后权益', '最大回撤'])
      this.details('行情覆盖', Object.entries(report.coverage ?? {}).map(([key, row]) => [
        key, row.first, row.last, row.source, String(row.action_days),
      ]), ['证券', '首日', '末日', '来源', '公司行为日数'])
    } else if (report.result) {
      this.addText('h3', String(report.result.analysis ?? '研究结果'))
      const pre = document.createElement('pre')
      pre.className = 'qr-report-data'
      pre.textContent = JSON.stringify(report.result, null, 2)
      this.result.append(pre)
    }
  }

  private showTrack(track: Track & { results: Record<string, Result> }): void {
    this.report = undefined
    this.result.replaceChildren()
    this.status.textContent = [statusLabels[track.live_status] ?? track.live_status, track.last_day, track.error, '实际投入 0 元']
      .filter(Boolean).join(' · ')
    this.addResults(track.results, '零投入纸面结果')
  }

  private addText(tag: 'h3', label: string): void {
    const heading = document.createElement(tag)
    heading.textContent = label
    this.result.append(heading)
  }

  private addResults(results: Record<string, Result>, label: string): void {
    this.addText('h3', label)
    this.result.append(this.table(['方案', '费后期末', '最大回撤', '成交费用', '主策略多赚'],
      Object.entries(results).map(([key, row]) => [row.label ?? this.catalog?.strategies.find(item => item.id === key)?.label ?? key,
        cash(row.equity), percentage(row.max_drawdown), cash(row.cost), row.difference == null ? '—' : cash(row.difference)])))
  }

  private details(title: string, rows: string[][], headers: string[]): void {
    const section = document.createElement('details')
    const label = document.createElement('summary')
    label.textContent = `${title}（${rows.length}）`
    section.append(label)
    section.addEventListener('toggle', () => {
      if (section.open && section.children.length === 1) section.append(this.table(headers, rows))
    })
    this.result.append(section)
  }

  private table(headers: string[], rows: string[][]): HTMLElement {
    const container = document.createElement('div')
    container.className = 'qr-workbench-table'
    const table = document.createElement('table')
    const heading = table.createTHead().insertRow()
    for (const name of headers) {
      const cell = document.createElement('th')
      cell.scope = 'col'
      cell.textContent = name
      heading.append(cell)
    }
    const body = table.createTBody()
    for (const cells of rows) {
      const tr = body.insertRow()
      for (const value of cells) tr.insertCell().textContent = value
    }
    container.append(table)
    return container
  }
}
