import './factor-research.css'

export type ResearchDefinition = {
  id?: string
  version?: number
  label: string
  formula: string
  mode: 'rank' | 'event'
  direction: number
  threshold: number
  family?: string
}
type Definition = ResearchDefinition
type Statistics = {
  start: string
  end: string
  days: number
  observations: number
  equity: number
  benchmark_equity: number
  excess_cash: number
  max_drawdown: number
  cost: number
  turnover: number
  rank_ic: number | null
  event_spread: number | null
  adjusted_p?: number | null
}
type Fill = { day: string; signal: string; symbol: string; side: string; quantity: number; price: number; cost: number }
type Blocked = { day: string; symbol: string; reason: string }
type WindowReport = Statistics & { fills: Fill[]; blocked: Blocked[] }
type Coverage = Record<string, {
  days: number; first: string; last: string; source: string; action_days: number; has_adjusted?: boolean
}>
type Comparison = {
  equity: number; cost: number; max_drawdown: number; equal_weight_equity: number; excess_cash: number
  equal_weight_drawdown: number; buy_hold_equity: number | null; buy_hold_drawdown: number | null
  excess_buy_hold: number | null
}
type AnnualPeriod = Comparison & {
  start: string; end: string; days: number; eligible: boolean; signals: number; benchmark_days: number
  stress: Comparison
}
type AnnualValidation = {
  benchmark_symbol: string; benchmark_source?: string; cost_multiplier: number; full: AnnualPeriod; years: AnnualPeriod[]
}
type Report = {
  id: string
  status: string
  factor: Definition
  search: WindowReport
  holdout: WindowReport
  missing_fields: string[]
  coverage: Coverage
  validation?: AnnualValidation
}
type Candidate = Definition & { search: Statistics; holdout: Statistics; validation?: AnnualValidation }
type Discovery = {
  attempted: number
  candidates: Candidate[]
  excluded: (Definition & { reason: string; fields?: string[] })[]
  coverage: Coverage
}
type Track = {
  id: string
  factor: Definition
  status: string
  live_status: string
  error?: string
  last_day?: string
  actual_cash: number
  summary?: Statistics
  account?: { last_day?: string; pending: { signal: string; weights: Record<string, number> } | null; fills: Fill[]; blocked: Blocked[] }
}
type Catalog = { symbols: string[]; families: string[]; templates: Definition[] }

const familyNames: Record<string, string> = {
  volume: '放量', momentum: '动量', reversion: '反转与均值回归', trend: '均线和趋势', volatility: '波动',
  relative: '相对强弱', event: '市场事件', value: '估值和股息', blend: '组合',
}
const statusNames: Record<string, string> = {
  updated: '已更新', updated_with_gaps: '已更新，部分报价缺失', waiting_for_market: '等待新交易日',
  waiting_for_data: '等待行情', update_failed: '更新失败', stopped: '已停止',
  missing_fields: '缺少字段', insufficient_observations: '有效观察不足', outside_top_12: '搜索排名超出前 12',
  missing_bar: '缺少当日报价', zero_volume: '无成交量', price_limit_or_guard: '限价或保护阈值',
  cash_or_lot: '可用现金或整手不足',
}

export async function request<T>(path: string, payload?: object): Promise<T> {
  const response = await fetch(`/api/fund-quant/factor-research${path}`, payload ? {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  } : undefined)
  const result = await response.json().catch(() => ({}))
  if (!response.ok || !result.success) {
    throw new Error(typeof result.detail === 'string' ? result.detail : `请求失败（${response.status}）`)
  }
  return result.data as T
}

export const getResearchFactors = () => request<ResearchDefinition[]>('/factors')

const money = (value: number) => value.toLocaleString('zh-CN', { maximumFractionDigits: 2, minimumFractionDigits: 2 })
const pct = (value: number) => `${(value * 100).toFixed(2)}%`
const optionalMoney = (value: number | null | undefined) => value == null ? '—' : money(value)
const title = (item: Definition) => `${item.label}${item.version ? ` · v${item.version}` : ''}`

function table(headers: string[], rows: (string | HTMLElement)[][]): HTMLElement {
  const wrapper = document.createElement('div')
  wrapper.className = 'fr-table'
  const element = document.createElement('table')
  const heading = element.createTHead().insertRow()
  for (const label of headers) {
    const cell = document.createElement('th')
    cell.scope = 'col'
    cell.textContent = label
    heading.append(cell)
  }
  const body = element.createTBody()
  for (const values of rows) {
    const row = body.insertRow()
    for (const value of values) {
      const cell = row.insertCell()
      if (typeof value === 'string') cell.textContent = value
      else cell.append(value)
    }
  }
  wrapper.append(element)
  return wrapper
}

function details(label: string, content: HTMLElement): HTMLElement {
  const element = document.createElement('details')
  const summary = document.createElement('summary')
  summary.textContent = label
  element.append(summary, content)
  return element
}

function coverage(data: Coverage): HTMLElement {
  return details('行情覆盖和来源', table(['代码', '交易日', '区间', '来源', '有复权字段', '记录分红或折算的日期'],
    Object.entries(data).map(([s, v]) => [s, String(v.days), `${v.first} 至 ${v.last}`, v.source,
      v.has_adjusted === undefined ? '—' : v.has_adjusted ? '有' : '无', String(v.action_days)])))
}

function annualValidation(report: AnnualValidation, label: string): HTMLElement {
  const section = document.createElement('div')
  const note = document.createElement('p')
  note.className = 'qr-description'
  const source = report.benchmark_source ? `（${report.benchmark_source}）` : ''
  note.textContent = `逐年从相同本金重跑。基准为同池等权及 ${report.benchmark_symbol} 买入持有${source}。压力情景将佣金、最低佣金和滑点乘 ${report.cost_multiplier}，印花税率保持原值。缺行情或无法成交的买入持有结果显示为 —。`
  const rows = [report.full, ...report.years].map((row, index) => [
    index === 0 ? '连续样本外' : row.start.slice(0, 4),
    `${row.start} 至 ${row.end}`,
    index > 0 && !row.eligible ? `${row.days}（样本期短）` : String(row.days),
    String(row.signals), `${row.benchmark_days}/${row.days}`,
    money(row.excess_cash), optionalMoney(row.excess_buy_hold),
    pct(row.max_drawdown), money(row.cost),
    money(row.stress.excess_cash), optionalMoney(row.stress.excess_buy_hold),
    pct(row.stress.max_drawdown), money(row.stress.cost),
  ])
  section.append(note, table([
    '窗口', '区间', '交易日', '有目标期数', '基准行情覆盖', '费后超额 / 等权', '费后超额 / 买入持有',
    '最大回撤', '执行成本', '压力超额 / 等权', '压力超额 / 买入持有', '压力回撤', '压力执行成本',
  ], rows))
  return details(label, section)
}

function fills(items: Fill[], rejected: Blocked[]): HTMLElement {
  const result = document.createElement('div')
  result.append(table(['日期', '信号日', '代码', '方向', '股/份', '价格', '手续费'],
    items.slice(-100).map(f => [f.day, f.signal, f.symbol, f.side === 'buy' ? '买入' : '卖出',
      String(f.quantity), f.price.toFixed(4), money(f.cost)])))
  if (rejected.length) {
    result.append(table(['日期', '代码', '未成交原因'], rejected.slice(-100).map(f =>
      [f.day, f.symbol, statusNames[f.reason] || f.reason])))
  }
  return details(`成交 ${items.length} 笔 / 未成交 ${rejected.length} 笔（各显示最近 100 条）`, result)
}

export class FactorResearchPanel {
  private root: HTMLElement
  private catalog: Catalog | undefined
  private factors: Definition[] = []
  private editing: Definition | undefined
  private report: Report | undefined
  private busy = false
  private pendingSelection?: { code?: string; factor?: Definition }

  constructor(root: HTMLElement) {
    this.root = root
    root.innerHTML = `
      <details class="factor-research" open>
        <summary>因子挖掘与回测</summary>
        <section class="fr-body">
          <p class="qr-description">使用场内价格和成交量日线，按下一交易日模拟执行，比较费后表现并跟踪新信号。</p>
          <div class="fr-fields">
            <label class="fr-codes">研究池 <input data-fr="symbols" placeholder="用逗号分隔的证券代码"></label>
            <label>开始日期 <input data-fr="start" type="date"></label>
            <label>结束日期 <input data-fr="end" type="date"></label>
            <label>调仓间隔（交易日） <input data-fr="horizon" type="number" min="1" max="60" value="5"></label>
            <label>最多持有 <input data-fr="top" type="number" min="1" max="12" value="1"></label>
            <label>名义资金（元） <input data-fr="initial" type="number" min="1000" max="10000000" value="50000"></label>
            <label>买入持有 ETF 基准 <input data-fr="benchmark" value="510300" inputmode="numeric" maxlength="6"></label>
          </div>
          <div class="fr-actions">
            <label><input data-fr="validation" type="checkbox" checked> 逐年样本外与双倍成本复核（日期留空默认近 5 年）</label>
            <label>因子家族 <select data-fr="family"><option value="">全部</option></select></label>
            <button type="button" class="btn btn-primary" data-act="discover">自动挖掘</button>
          </div>
          <div data-fr="discovery"></div>
          <div class="fr-divider"></div>
          <div class="fr-fields">
            <label>已保存版本 <select data-fr="saved"><option value="">新因子</option></select></label>
            <label>从模板开始 <select data-fr="template"><option value="">选择模板</option></select></label>
            <label>名称 <input data-fr="label" maxlength="80" placeholder="例如上涨放量"></label>
            <label>信号类型 <select data-fr="mode"><option value="rank">截面排序</option><option value="event">阈值事件</option></select></label>
            <label>方向 <select data-fr="direction"><option value="" disabled>请选择验证方向</option><option value="1" selected>越大越优</option><option value="-1">越小越优</option></select></label>
            <label>方向调整后阈值 <input data-fr="threshold" type="number" step="any" value="0"></label>
            <label class="fr-codes">公式 <input data-fr="formula" maxlength="512" placeholder="volume / mean(lag(volume, 1), 20)"></label>
          </div>
          <div class="fr-actions">
            <button type="button" class="btn btn-outline" data-act="save">保存因子</button>
            <button type="button" class="btn btn-primary" data-act="test">回测已保存版本</button>
            <button type="button" class="btn btn-outline" data-act="start" disabled>开始零投入跟踪</button>
          </div>
          <p data-fr="status" role="status" aria-live="polite">正在读取因子目录…</p>
          <div data-fr="report"></div>
          <div class="fr-divider"></div>
          <div class="fr-actions">
            <strong>模拟跟踪</strong>
            <button type="button" class="btn btn-outline" data-act="tracks">刷新会话</button>
          </div>
          <div data-fr="tracks"></div>
          <div data-fr="track"></div>
        </section>
      </details>`
    this.bind('discover', () => this.discover())
    this.bind('save', () => this.save())
    this.bind('test', () => this.test())
    this.bind('start', () => this.start())
    this.bind('tracks', () => this.loadTracks())
    this.field<HTMLSelectElement>('saved').addEventListener('change', () => {
      const select = this.field<HTMLSelectElement>('saved')
      const t = select.value === '' ? undefined : this.factors[Number(select.value)]
      this.clearReport()
      this.editing = t
      this.fill(t)
    })
    this.field<HTMLSelectElement>('template').addEventListener('change', () => {
      const value = this.value('template')
      const item = value === '' ? undefined : this.catalog?.templates[Number(value)]
      if (item) this.useTemplate(item)
    })
    this.field('validation').addEventListener('change', () => {
      this.field('benchmark').disabled = !this.field('validation').checked
    })
    for (const name of ['symbols', 'start', 'end', 'horizon', 'top', 'initial', 'benchmark', 'validation',
      'label', 'formula', 'mode', 'direction', 'threshold']) {
      this.field(name).addEventListener('input', () => this.clearReport())
    }
    this.perform(() => this.initialize())
  }

  open(selection: { code?: string; factor?: Definition }): void {
    this.pendingSelection = selection
    if (!this.busy) this.applySelection()
  }

  private applySelection(): void {
    const selection = this.pendingSelection
    if (!selection) return
    this.pendingSelection = undefined
    if (selection.code) {
      this.field('symbols').value = selection.code
      this.field<HTMLElement>('discovery').replaceChildren()
      this.clearReport()
    }
    const factor = selection.factor
    if (!factor) return
    this.clearReport()
    this.editing = factor.id ? factor : undefined
    const select = this.field<HTMLSelectElement>('saved')
    let index = this.factors.findIndex(item => item.id === factor.id && item.version === factor.version)
    if (factor.id && index < 0) {
      index = this.factors.push(factor) - 1
      select.add(new Option(title(factor), String(index)))
    }
    select.value = index < 0 ? '' : String(index)
    this.field('template').value = ''
    this.fill(factor)
  }

  private field<T extends HTMLElement = HTMLInputElement>(name: string): T {
    return this.root.querySelector<T>(`[data-fr="${name}"]`)!
  }

  private value(name: string): string { return this.field(name).value }

  private button(name: string): HTMLButtonElement {
    return this.root.querySelector<HTMLButtonElement>(`[data-act="${name}"]`)!
  }

  private bind(name: string, callback: () => Promise<void>): void {
    this.button(name).addEventListener('click', () => this.perform(callback))
  }

  private perform(callback: () => Promise<void>): void {
    if (this.busy) return
    this.busy = true
    const status = this.field<HTMLElement>('status')
    status.textContent = '正在处理行情和账户…'
    status.dataset.error = 'false'
    this.root.querySelectorAll<HTMLButtonElement>('button').forEach(b => { b.disabled = true })
    void callback().then(() => { status.textContent = '' }).catch(error => {
      status.textContent = error instanceof Error ? error.message : String(error)
      status.dataset.error = 'true'
    }).finally(() => {
      this.busy = false
      this.root.querySelectorAll<HTMLButtonElement>('button').forEach(b => { b.disabled = false })
      this.applySelection()
      this.button('start').disabled = this.report?.status !== 'verified'
    })
  }

  private async initialize(): Promise<void> {
    this.catalog = await request<Catalog>('/catalog')
    this.field('symbols').value = this.catalog.symbols.join(', ')
    for (const key of this.catalog.families) {
      this.field<HTMLSelectElement>('family').add(new Option(familyNames[key] || key, key))
    }
    this.catalog.templates.forEach((t, i) => this.field<HTMLSelectElement>('template').add(new Option(t.label, String(i))))
    await this.loadFactors()
    await this.loadTracks()
  }

  private async loadFactors(): Promise<void> {
    this.factors = await getResearchFactors()
    const select = this.field<HTMLSelectElement>('saved')
    select.replaceChildren(new Option('新因子', ''))
    this.factors.forEach((t, i) => select.add(new Option(title(t), String(i))))
    const index = this.factors.findIndex(t => t.id === this.editing?.id && t.version === this.editing?.version)
    select.value = index < 0 ? '' : String(index)
  }

  private clearReport(): void {
    this.report = undefined
    this.field<HTMLElement>('report').replaceChildren()
    this.button('start').disabled = true
  }

  private fill(item?: Definition): void {
    this.field('label').value = item?.label ?? ''
    this.field('formula').value = item?.formula ?? ''
    this.field('mode').value = item?.mode ?? 'rank'
    this.field('direction').value = item?.direction === 0 ? '' : String(item?.direction ?? 1)
    this.field('threshold').value = String(item?.threshold ?? 0)
  }

  private useTemplate(item: Definition): void {
    this.editing = undefined
    this.field('saved').value = ''
    this.clearReport()
    this.fill(item)
    this.field('formula').focus()
  }

  private settings() {
    return {
      symbols: this.value('symbols').split(/[,，\s]+/).filter(Boolean),
      start: this.value('start') || null, end: this.value('end') || null,
      horizon: Number(this.value('horizon')), top: Number(this.value('top')), initial: Number(this.value('initial')),
      validation: this.field('validation').checked, benchmark_symbol: this.value('benchmark').trim(),
    }
  }

  private draft(): Definition {
    if (!this.value('direction')) throw new Error('请选择因子的验证方向。')
    return { id: this.editing?.id, label: this.value('label').trim(), formula: this.value('formula').trim(),
      mode: this.value('mode') as Definition['mode'], direction: Number(this.value('direction')),
      threshold: Number(this.value('threshold')) }
  }

  private async discover(): Promise<void> {
    const family = this.value('family')
    const result = await request<Discovery>('/discover', { ...this.settings(), ...(family ? { families: [family] } : {}) })
    const area = this.field<HTMLElement>('discovery')
    const label = document.createElement('p')
    label.textContent = `尝试 ${result.attempted} 项，候选 ${result.candidates.length} 项。按搜索期费后差额排序，留出期独立计算。`
    area.replaceChildren(label)
    if (result.candidates.length) {
      const hasValidation = result.candidates.some(t => t.validation)
      const comparisons = hasValidation ? ['买入持有超额（元）', '压力等权超额（元）'] : []
      area.append(table(['候选', '搜索期净差（元）', '留出期等权超额（元）', ...comparisons, '留出期回撤', '搜索期校正 p 值', '操作'],
        result.candidates.map(t => {
          const button = document.createElement('button')
          button.type = 'button'
          button.className = 'btn btn-sm btn-outline'
          button.textContent = '载入公式'
          button.addEventListener('click', () => this.useTemplate(t))
          const full = t.validation?.full
          const extra = hasValidation ? [optionalMoney(full?.excess_buy_hold), optionalMoney(full?.stress.excess_cash)] : []
          return [t.label, money(t.search.excess_cash), money(t.holdout.excess_cash), ...extra, pct(t.holdout.max_drawdown),
            t.search.adjusted_p?.toFixed(3) ?? '—', button]
        })))
      for (const candidate of result.candidates) {
        if (candidate.validation) {
          area.append(annualValidation(candidate.validation, `${candidate.label} · 年度与成本`))
        }
      }
    }
    if (result.excluded.length) {
      area.append(details('查看未入选原因', table(['候选', '原因', '缺少字段'], result.excluded.map(t =>
        [t.label, statusNames[t.reason] || t.reason, (t.fields || []).join('、')]))))
    }
    area.append(coverage(result.coverage))
  }

  private async save(): Promise<void> {
    this.clearReport()
    this.editing = await request<Definition>('/factors', this.draft())
    await this.loadFactors()
  }

  private async test(): Promise<void> {
    const saved = this.editing
    if (!saved?.id || !saved.version) throw new Error('请先保存因子公式')
    const draft = this.draft()
    if (draft.label !== saved.label || draft.formula !== saved.formula || draft.mode !== saved.mode ||
        draft.direction !== saved.direction || draft.threshold !== saved.threshold) {
      throw new Error('公式或参数已修改，请先保存新版本')
    }
    const result = await request<Report>('/test', { factor_id: saved.id, version: saved.version, settings: this.settings() })
    this.report = result
    const label = document.createElement('p')
    label.textContent = result.status === 'verified'
      ? `${title(result.factor)} · 已完成。等权为同池同频对照。原价账仅计入有记录的分红与折算。`
      : `有效样本不足${result.missing_fields.length ? `，缺少 ${result.missing_fields.join('、')}` : ''}。`
    const reportArea = this.field<HTMLElement>('report')
    reportArea.replaceChildren(label, table(
      ['区间', '日期', '样本数', '期末净额', '等权净额', '费后差额', '最大回撤', '执行成本', '累计换手', 'Rank IC', '事件差额'],
      [['搜索期', result.search], ['留出期', result.holdout]].map(([name, data]) => {
        const r = data as Statistics
        return [String(name), `${r.start} 至 ${r.end}`, String(r.observations), money(r.equity),
          money(r.benchmark_equity), money(r.excess_cash), pct(r.max_drawdown), money(r.cost), pct(r.turnover),
          r.rank_ic?.toFixed(3) ?? '—', r.event_spread === null ? '—' : pct(r.event_spread)]
      })), coverage(result.coverage), fills(result.holdout.fills, result.holdout.blocked))
    if (result.validation) reportArea.append(annualValidation(result.validation, '逐年样本外与成本压力'))
  }

  private async start(): Promise<void> {
    if (this.report?.status !== 'verified') throw new Error('请先完成因子回测')
    const result = await request<Track>('/tracks', { report_id: this.report.id })
    await this.loadTracks()
    await this.showTrack(result.id)
  }

  private async loadTracks(): Promise<void> {
    const sessions = await request<Track[]>('/tracks')
    const area = this.field<HTMLElement>('tracks')
    if (!sessions.length) {
      area.textContent = '暂无跟踪会话'
      return
    }
    area.replaceChildren(table(['冻结因子', '状态', '最后交易日', '实际投入', '操作'], sessions.map(item => {
      const button = document.createElement('button')
      button.type = 'button'
      button.className = 'btn btn-sm btn-outline'
      button.textContent = '查看'
      button.addEventListener('click', () => this.perform(() => this.showTrack(item.id)))
      return [title(item.factor), statusNames[item.live_status] || item.live_status,
        item.last_day || '—', `${money(item.actual_cash)} 元`, button]
    })))
  }

  private async showTrack(id: string): Promise<void> {
    const session = await request<Track>(`/tracks/${encodeURIComponent(id)}`)
    const area = this.field<HTMLElement>('track')
    const summary = document.createElement('p')
    const account = session.account
    const value = session.summary
    const latest = account?.last_day ?? '等待首个新交易日'
    summary.textContent = `${title(session.factor)} · ${latest} · 实际投入 ${money(session.actual_cash)} 元`
      + (value ? ` · 模拟净额 ${money(value.equity)} 元 · 费后净差 ${money(value.excess_cash)} 元 · 回撤 ${pct(value.max_drawdown)}` : '')
    area.replaceChildren(summary)
    if (session.error || account?.pending) {
      const note = document.createElement('p')
      note.textContent = session.error || `待执行信号 ${account?.pending?.signal}（下一交易日）`
      area.append(note)
    }
    if (session.status === 'running') {
      const actions = document.createElement('div')
      actions.className = 'fr-actions'
      for (const [action, text] of [['run', '更新行情'], ['stop', '停止跟踪']]) {
        const button = document.createElement('button')
        button.type = 'button'
        button.className = 'btn btn-sm btn-outline'
        button.textContent = text
        button.addEventListener('click', () => this.perform(async () => {
          await request(`/tracks/${encodeURIComponent(id)}/${action}`, {})
          await this.loadTracks()
          await this.showTrack(id)
        }))
        actions.append(button)
      }
      area.append(actions)
    }
    if (account) area.append(fills(account.fills, account.blocked))
  }
}
