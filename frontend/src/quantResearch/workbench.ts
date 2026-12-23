import { request } from './daily'
import { ConditionEditor, conditionEditorMarkup, type Conditions, type FactorChoice } from './strategy-conditions'

type Choice = { id: string; label: string }
type Preset = Choice & {
  weights: Record<string, number>; volatility_days: number; target_volatility: number
  cash_mode: string; monthly_contribution: number; cash_threshold: number; conditions?: Conditions; period: string
}
type Saved = {
  id: string; version: number; label: string; strategy: string
  rules: Record<string, Omit<Preset, 'id'>>; settings: Record<string, number>
}
type Method = Choice & { mode: 'daily' | 'archive' | 'requires_data'; missing: string[] }
type Correction = { recorded_at: string; affected_from: string; changes: Array<{ symbol: string; date: string }>; superseded: { accounts?: Record<string, { fills: Result['fills'] }> } }
type Track = { id: string; strategy: string; label?: string; status: string; live_status: string; last_day?: string; error?: string; symbols?: string[]; after?: string; settings?: Record<string, number>; replayed_sessions?: string[]; corrections?: Correction[] }
type Result = {
  label?: string; equity: number; max_drawdown: number; cost: number; difference?: number
  profit?: number; invested?: number; available_cash?: number; weight_error_pp?: number
  positions?: Record<string, number>; missing_signals?: string[]; current_weights_pct?: Record<string, number>
  pending?: { signal: string; weights: Record<string, number> } | null
  fills: Array<{ day: string; signal: string; symbol: string; side: string; quantity: number; price: number; cost: number }>
  blocked: Array<{ day: string; symbol: string; reason: string }>
  curve: Array<{ date: string; equity: number }>
}
type Report = {
  id: string; kind: 'portfolio' | 'method'; start?: string; end?: string; strategy?: string
  results?: Record<string, Result>; stress_15?: Record<string, Result>; stress?: Record<string, Result>; result?: Record<string, unknown>
  annual?: Array<{ year: number; sessions: number; results: Record<string, Result> }>
  coverage?: Record<string, { first: string; last: string; source: string; action_days: number; has_adjusted: boolean }>
}
type Catalog = {
  strategies: Preset[]
  methods: Method[]
  reports: Array<Choice & { kind: Report['kind']; symbols: string[] }>
  tracks: Track[]
  saved_strategies: Saved[]
  condition_factors: FactorChoice[]
}

const cash = (value: number) => value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
const percentage = (value: number) => `${(100 * value).toFixed(2)}%`
const goldEtfs = new Set(['518880', '518800', '159934', '159937', '518850', '518860'])
const goldOnly = (weights: Record<string, number>) => {
  const codes = Object.entries(weights).filter(([, weight]) => weight > 0).map(([code]) => code)
  return codes.length > 0 && codes.every(code => goldEtfs.has(code))
}
const statusLabels: Record<string, string> = {
  waiting_for_market: '等待新交易日', waiting_for_data: '等待行情', waiting_for_calendar: '等待交易日历', waiting_for_liquidity: '成交量不足，等待核对', waiting_for_priority: '买入优先级待核对', updated: '已更新',
  updated_with_gaps: '已更新，历史行情有缺口', update_failed: '更新失败',
  stopped: '已停止', waiting_for_schedule_review: '旧策略周期待核对', missing_bar: '缺行情', suspended: '停牌', zero_volume: '当日无成交',
  price_limit_or_guard: '触及限价或价格保护', cash_or_lot: '可用现金或整手不足',
}

export class StrategyWorkbench {
  private catalog?: Catalog
  private busy = false
  private report?: Report
  private dirty = false
  private readonly editor: ConditionEditor
  private readonly form: HTMLFormElement
  private readonly select: HTMLSelectElement
  private readonly reports: HTMLSelectElement
  private readonly tracks: HTMLSelectElement
  private readonly status: HTMLElement
  private readonly result: HTMLElement
  private readonly setup: HTMLElement

  constructor(private readonly root: HTMLElement, private readonly strategiesOnly = false, private readonly goldEtfOnly = false) {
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
          <label data-cash hidden>每月投入（元）<input name="monthly_contribution" type="number" min="1" max="1000000"></label>
          <label data-threshold hidden>卖出偏离阈值（百分点）<input name="cash_threshold" type="number" min="0.01" max="100" step="0.01"></label>
          <label data-name hidden>策略名称<input name="strategy_label" maxlength="80"></label>
          <label data-condition-period hidden>条件判断周期<select name="condition_period"><option value="daily">每日</option><option value="month">月末</option><option value="quarter">季末</option><option value="year">年末</option></select></label>
          ${conditionEditorMarkup}
          <label data-vol hidden>波动窗口（日）<input name="volatility_days" type="number" min="2" max="252"></label>
          <label data-vol hidden>目标年化波动（%）<input name="target_volatility" type="number" min="1" max="100" step=".1"></label>
          <label data-symbols hidden>证券（用逗号分隔）<input name="symbols" value="510300,510500,515450,512800,600036,600519"></label>
          <button type="button" class="btn btn-outline" data-save hidden>保存策略</button>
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
    this.editor = new ConditionEditor(this.form.querySelector<HTMLElement>('[data-conditions]')!, () => this.edit())
    this.select.onchange = () => { this.report = undefined; this.configure() }
    this.form.oninput = event => {
      const target = event.target
      if ((target instanceof HTMLInputElement || target instanceof HTMLSelectElement)
          && !['choice', 'start', 'end'].includes(target.name)) this.edit()
    }
    this.button('save').onclick = () => void this.perform(() => this.save())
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
      const saved = this.saved()
      const source = saved && !this.dirty ? { strategy_id: saved.id, version: saved.version }
        : { report_id: this.report!.id }
      const item = await request<Track>('/tracks', source)
      await this.load()
      this.tracks.value = item.id
      this.showTrack(await request<Track & { results: Record<string, Result> }>('/tracks/' + item.id))
    })
    for (const action of ['update', 'stop']) this.button(action).onclick = () => void this.perform(async () => {
      const id = this.tracks.value
      const track = await request<Track & { results: Record<string, Result> }>(
        `/tracks/${id}/${action === 'update' ? 'run' : 'stop'}`, {},
      )
      const entry = this.catalog?.tracks.find(item => item.id === id)
      if (entry) Object.assign(entry, { status: track.status, live_status: track.live_status })
      if (this.tracks.value === id) this.showTrack(track)
    })
  }

  private button(name: string): HTMLButtonElement { return this.root.querySelector(`[data-${name}]`)! }

  async load(): Promise<void> {
    try {
      const old = this.select.value
      this.catalog = await request<Catalog>('/workbench')
      if (this.goldEtfOnly) {
        this.catalog.strategies = this.catalog.strategies.filter(item => goldOnly(item.weights))
        this.catalog.saved_strategies = this.catalog.saved_strategies.filter(item =>
          Object.values(item.rules).every(rule => goldOnly(rule.weights)))
        this.catalog.reports = this.catalog.reports.filter(item =>
          item.kind === 'portfolio' && item.symbols.length > 0 && item.symbols.every(code => goldEtfs.has(code)))
        this.catalog.tracks = this.catalog.tracks.filter(item =>
          item.symbols?.length && item.symbols.every(code => goldEtfs.has(code)))
      }
      this.select.replaceChildren()
      const groups = [
        ['引擎策略', 's', this.catalog.strategies],
        ['新建', 'c', this.strategiesOnly ? [] : [{ id: 'conditions', label: '因子条件策略' }]],
        ['已保存策略', 'd', this.catalog.saved_strategies.map(item => ({
          id: item.id + '/' + item.version, label: item.label + ' · v' + item.version,
        }))],
        ['研究方法', 'm', this.strategiesOnly ? [] : this.catalog.methods],
      ] as const
      for (const [title, prefix, items] of groups) {
        if (!items.length) continue
        const group = document.createElement('optgroup')
        group.label = title
        for (const item of items) group.append(new Option(item.label, `${prefix}:${item.id}`))
        this.select.append(group)
      }
      this.select.value = old || (this.goldEtfOnly ? 's:hold_gold' : 's:dividend_low_vol')
      this.options(this.reports, '选择历史报告', this.catalog.reports.filter(
        report => !this.strategiesOnly || report.kind === 'portfolio',
      ))
      this.options(this.tracks, '选择纸面账户', this.catalog.tracks.map(item => ({
        id: item.id, label: item.label ?? this.catalog?.strategies.find(row => row.id === item.strategy)?.label ?? item.strategy,
      })))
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

  private field(name: string): HTMLInputElement {
    return this.form.elements.namedItem(name) as HTMLInputElement
  }

  private saved(): Saved | undefined {
    if (!this.select.value.startsWith('d:')) return
    return this.catalog?.saved_strategies.find(item => item.id + '/' + item.version === this.select.value.slice(2))
  }

  private preset(): Omit<Preset, 'id'> | undefined {
    const saved = this.saved()
    return saved ? saved.rules[saved.strategy]
      : this.catalog?.strategies.find(item => this.select.value === 's:' + item.id)
  }

  private conditional(): boolean {
    return this.select.value === 'c:conditions' || this.saved()?.strategy === 'conditions'
  }

  private edit(): void {
    this.dirty = true
    this.report = undefined
    if (this.saved()) this.status.textContent = this.strategiesOnly
      ? "参数已修改，请在量化研究中保存新版本后再运行。" : "参数已修改，请先保存新版本。"
    this.buttons()
  }

  private configure(): void {
    const id = this.select.value.slice(2)
    const preset = this.preset()
    const saved = this.saved()
    const condition = this.conditional()
    const method = this.catalog?.methods.find(item => this.select.value === 'm:' + item.id)
    this.dirty = false
    for (const label of this.form.querySelectorAll<HTMLElement>('[data-fee]')) label.hidden = !preset && !condition
    for (const label of this.form.querySelectorAll<HTMLElement>('[data-vol]')) label.hidden = !preset?.volatility_days
    const configurable = !method || method.mode === 'daily' || ['share_classes', 'active_funds', 'cash_flow_styles'].includes(id)
    for (const label of this.form.querySelectorAll<HTMLElement>('[data-window]')) label.hidden = !configurable
    this.form.querySelector<HTMLElement>('[data-symbols]')!.hidden = method?.mode !== 'daily'
    this.form.querySelector<HTMLElement>('[data-name]')!.hidden = this.strategiesOnly || (!preset && !condition)
    this.form.querySelector<HTMLElement>('[data-condition-period]')!.hidden = !condition
    const conditionPeriod = this.form.elements.namedItem('condition_period') as HTMLSelectElement
    conditionPeriod.value = preset?.period ?? 'daily'
    this.form.querySelector<HTMLElement>('[data-cash]')!.hidden = !preset?.cash_mode
    this.form.querySelector<HTMLElement>('[data-threshold]')!.hidden = preset?.cash_mode !== 'threshold'
    this.button('save').hidden = this.strategiesOnly || (!preset && !condition)
    this.button('save').textContent = saved ? '保存新版本' : '保存策略'
    this.field('strategy_label').value = saved?.label ?? preset?.label ?? ''
    this.field('weights').disabled = !preset && !condition
    this.field('weights').value = preset
      ? Object.entries(preset.weights).map(([symbol, weight]) => symbol + '=' + Number((100 * weight).toPrecision(12))).join(', ')
      : condition ? '510300=100' : ''
    this.field('initial').value = String(saved?.settings.initial ?? 50000)
    this.field('commission').value = String(saved?.settings.commission ?? .0003)
    this.field('minimum_fee').value = String(saved?.settings.minimum_fee ?? 5)
    this.field('slippage').value = String(saved?.settings.slippage ?? .0001)
    this.field('monthly_contribution').value = String(preset?.monthly_contribution || 1000)
    this.field('cash_threshold').value = String(100 * (preset?.cash_threshold ?? .05))
    const benchmark = this.form.elements.namedItem('benchmark') as HTMLSelectElement
    this.options(benchmark, '使用预设对照', (this.catalog?.strategies ?? []).filter(
      candidate => Boolean(candidate.cash_mode) === Boolean(preset?.cash_mode)
        && (!this.goldEtfOnly || goldOnly(candidate.weights)),
    ))
    benchmark.value = Object.keys(saved?.rules ?? {}).find(key => key !== saved?.strategy) ?? ''
    if (preset?.volatility_days) {
      this.field('volatility_days').value = String(preset.volatility_days)
      this.field('target_volatility').value = String(preset.target_volatility * 100)
    }
    this.editor.configure(condition, this.catalog?.condition_factors ?? [], preset?.conditions)
    this.setup.textContent = condition && !saved ? '组合因子条件后保存策略，即可回测或跟踪。'
      : preset ? Object.entries(preset.weights).map(([code, weight]) => code + ' ' + percentage(weight)).join(' · ')
        : method?.missing.length ? '缺少数据：' + method.missing.join('、')
          : method?.mode === 'archive' ? '使用本机已核验的公开研究样本。' : ''
    this.buttons()
  }

  private parameters(): Record<string, unknown> {
    const preset = this.preset()
    const result: Record<string, unknown> = {}
    if (this.conditional()) result.period = (this.form.elements.namedItem('condition_period') as HTMLSelectElement).value
    if (preset?.volatility_days) {
      result.volatility_days = Number(this.field('volatility_days').value)
      result.target_volatility = Number(this.field('target_volatility').value) / 100
    }
    const weights = this.field('weights').value.trim()
    if (weights) {
      const entries = weights.split(/[,，]/).map(item => item.trim().split('=').map(value => value.trim()))
      if (entries.some(([code, weight, ...rest]) => !/^\d{6}$/.test(code) || !weight || rest.length
        || !Number.isFinite(Number(weight))) || new Set(entries.map(entry => entry[0])).size !== entries.length) {
        throw new Error('权重格式示例：510300=60,511010=30,518880=10')
      }
      result.weights = Object.fromEntries(entries.map(([code, weight]) => [code, Number(weight) / 100]))
      if (this.goldEtfOnly && !goldOnly(result.weights as Record<string, number>)) {
        throw new Error('黄金 ETF 模拟只支持黄金 ETF 标的')
      }
    }
    if (preset?.cash_mode) {
      result.monthly_contribution = this.field('monthly_contribution').valueAsNumber
      result.cash_threshold = this.field('cash_threshold').valueAsNumber / 100
    }
    return result
  }

  private costs(): Record<string, number> {
    return Object.fromEntries(['initial', 'commission', 'minimum_fee', 'slippage'].map(
      key => [key, this.field(key).valueAsNumber],
    ))
  }

  private async save(): Promise<void> {
    const saved = this.saved()
    const template = saved?.strategy ?? this.select.value.slice(2)
    const benchmark = (this.form.elements.namedItem('benchmark') as HTMLSelectElement).value
    const label = this.field('strategy_label').value.trim()
    if (!label) throw new Error('请输入策略名称')
    const item = await request<Saved>('/workbench/definitions', {
      id: saved?.id, label, template, parameters: this.parameters(), settings: this.costs(),
      ...(this.conditional() ? { conditions: this.editor.read() } : {}),
      ...(benchmark ? { benchmarks: [benchmark] } : {}),
    })
    await this.load()
    this.select.value = 'd:' + item.id + '/' + item.version
    this.report = undefined
    this.configure()
    this.status.textContent = '已保存 v' + item.version + '，可直接开启零投入跟踪。'
  }

  private buttons(): void {
    const id = this.select.value.slice(2)
    const method = this.catalog?.methods.find(item => this.select.value === 'm:' + item.id)
    const track = this.catalog?.tracks.find(item => item.id === this.tracks.value)
    const saved = this.saved()
    this.form.querySelector<HTMLButtonElement>('[type=submit]')!.disabled =
      this.busy || !this.catalog || !id || !!method?.missing.length || (this.conditional() && !saved)
      || (Boolean(saved) && this.dirty)
    this.button('save').disabled = this.busy || !id
    this.button('start').disabled = this.busy || (this.report?.kind !== 'portfolio' && !(saved && !this.dirty))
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
    let endpoint: string
    const saved = this.saved()
    if (saved) {
      endpoint = '/workbench/definitions/' + saved.id + '/' + saved.version + '/run'
    } else if (mode === 's') {
      Object.assign(payload, this.costs())
      if (fields.get('benchmark')) payload.benchmarks = [fields.get('benchmark')]
      payload.parameters = this.parameters()
      endpoint = '/workbench/strategies/' + id
    } else {
      if (this.catalog!.methods.find(row => row.id === id)?.mode === 'daily') {
        payload.symbols = String(fields.get('symbols')).split(/[\s,，]+/).filter(Boolean)
      }
      endpoint = '/workbench/methods/' + id
    }
    const report = await request<Report>(endpoint, payload)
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
      if (report.stress_15) this.addResults(report.stress_15, '费用 1.5 倍')
      if (report.stress) this.addResults(report.stress, '费用翻倍')
      const strategy = report.results[report.strategy!]
      this.details('逐日权益', strategy.curve.map(row => [row.date, cash(row.equity)]), ['日期', '费后权益'])
      this.details('模拟成交', strategy.fills.map(row => [row.day, row.signal, row.symbol, row.side === 'buy' ? '买' : '卖',
        String(row.quantity), row.price.toFixed(4), cash(row.cost)]), ['交易日', '信号日', '证券', '方向', '份额', '成交价', '佣金'])
      this.details('未成交记录', strategy.blocked.map(row => [
        row.day, row.symbol, statusLabels[row.reason] ?? row.reason,
      ]), ['交易日', '证券', '原因'])
      this.details('分年独立回测（每年重新投入本金）', (report.annual ?? []).flatMap(row => Object.entries(row.results).map(([key, value]) => [
        String(row.year), String(row.sessions), report.results?.[key]?.label ?? key, cash(value.equity), percentage(value.max_drawdown),
      ])), ['年份', '交易日数', '策略', '费后权益', '最大回撤'])
      this.status.textContent += ' · 未提供复权价格或公司行为数据时，长期收益可能失真；事件数量不代表已核实无其他事件。'
      this.details('行情覆盖', Object.entries(report.coverage ?? {}).map(([key, row]) => [
        key, row.first, row.last, row.source, row.has_adjusted ? '有' : '未提供', String(row.action_days),
      ]), ['证券', '首日', '末日', '来源', '复权价格', '已记录公司行为日数'])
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
    this.status.textContent = [statusLabels[track.live_status] ?? track.live_status, track.last_day, track.error, track.replayed_sessions?.length ? `事后补算 ${track.replayed_sessions.length} 日` : '', track.corrections?.length ? `行情更正 ${track.corrections.length} 次` : '', '收盘日线模拟', '实际投入 0 元', '模拟接口、交易所撤销及特殊通知未接入']
      .filter(Boolean).join(' · ')
    if (track.settings) {
      this.status.textContent += ` · 冻结日 ${track.after} · 模拟佣金 ${percentage(track.settings.commission)}，最低 ${cash(track.settings.minimum_fee)} 元，单边滑点 ${percentage(track.settings.slippage)}`
    }
    this.addResults(track.results, '零投入纸面结果')
    if (track.corrections?.length) {
      this.details('行情修订记录', track.corrections.flatMap(c => c.changes.map(change => [
        c.recorded_at, change.symbol, change.date, c.affected_from,
      ])), ['记录时间', '证券', '修订日期', '重算起点'])
      this.details('修订前模拟成交（已被重算结果替代）', track.corrections.flatMap(c =>
        (c.superseded.accounts?.[track.strategy]?.fills ?? []).filter(fill => fill.day >= c.affected_from).map(fill => [
          c.recorded_at, fill.day, fill.signal, fill.symbol, fill.side === 'buy' ? '买' : '卖', String(fill.quantity),
        ])), ['修订时间', '原交易日', '原信号日', '证券', '方向', '份额'])
    }
    const strategy = track.results[track.strategy]
    const pending = strategy.pending
    if (pending) {
      this.details('待执行模拟信号', Object.entries(pending.weights).map(([symbol, weight]) => [
        pending.signal, symbol, weight === 0 ? '卖出' : '目标仓位', percentage(weight),
      ]), ['信号日', '证券', '方向', '目标权重'])
    } else {
      this.status.textContent += ' · 当前没有待执行模拟信号'
    }
    this.details('当前持仓', Object.entries(strategy.positions ?? {}).map(([symbol, units]) => [
      symbol, String(units), strategy.current_weights_pct?.[symbol] == null ? '—'
        : strategy.current_weights_pct[symbol].toFixed(2) + '%',
    ]), ['证券', '份额', '仓位'])
    this.details('模拟成交', strategy.fills.map(row => [
      row.day, row.signal, row.symbol, row.side === 'buy' ? '买' : '卖', String(row.quantity),
    ]), ['交易日', '信号日', '证券', '方向', '份额'])
    this.details('未成交记录', strategy.blocked.map(row => [
      row.day, row.symbol, statusLabels[row.reason] ?? row.reason,
    ]), ['交易日', '证券', '原因'])
    if (strategy.missing_signals?.length) {
      this.status.textContent += ' · 缺因子数据：' + strategy.missing_signals.join('、')
    }
  }

  private addText(tag: 'h3', label: string): void {
    const heading = document.createElement(tag)
    heading.textContent = label
    this.result.append(heading)
  }

  private addResults(results: Record<string, Result>, label: string): void {
    this.addText('h3', label)
    const cashFlow = Object.values(results).some(row => row.invested != null)
    const headers = ['方案', '费后期末', '最大回撤', '成交费用', '主策略多赚']
    if (cashFlow) headers.push('累计模拟入金', '费后盈亏', '可用现金', '平均权重偏差')
    this.result.append(this.table(headers, Object.entries(results).map(([key, row]) => {
      const cells = [row.label ?? this.catalog?.strategies.find(item => item.id === key)?.label ?? key,
        cash(row.equity), percentage(row.max_drawdown), cash(row.cost), row.difference == null ? '—' : cash(row.difference)]
      if (cashFlow) {
        cells.push(row.invested == null ? '—' : cash(row.invested), row.profit == null ? '—' : cash(row.profit),
          row.available_cash == null ? '—' : cash(row.available_cash),
          row.weight_error_pp == null ? '—' : row.weight_error_pp.toFixed(2) + ' 个百分点')
      }
      return cells
    })))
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
