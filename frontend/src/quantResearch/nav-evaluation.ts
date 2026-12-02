import { fundQuantApi, type FactorEvaluationReport, type FactorMeta } from '../fundQuant/api'

export class NavEvaluation {
  private readonly form: HTMLFormElement
  private readonly codes: HTMLInputElement
  private readonly factor: HTMLSelectElement
  private readonly start: HTMLInputElement
  private readonly end: HTMLInputElement
  private readonly status: HTMLElement
  private readonly report: HTMLElement
  private readonly submit: HTMLButtonElement
  private selectedFactor?: string
  private loaded = false
  private loading = false
  private requestId = 0

  constructor(root: HTMLElement, private readonly getFactors: () => Promise<FactorMeta[]>) {
    root.innerHTML = `
      <section class="qr-card">
        <h2>基金净值评价</h2>
        <p class="qr-description">用本地历史净值计算截面 IC、分组收益和因子衰减。每期至少需要 30 只有效基金，分组收益未计入实际申赎费用。</p>
        <form class="qr-form fr-fields">
          <label class="fr-codes">基金池 <input name="codes" required placeholder="用逗号分隔的六位基金代码"></label>
          <label>因子 <select name="factor" required disabled><option value="">加载因子…</option></select></label>
          <label>开始日期 <input name="start" type="date" required></label>
          <label>结束日期 <input name="end" type="date" required></label>
          <button type="submit" class="btn btn-primary" disabled>开始评价</button>
        </form>
        <p class="qr-status" role="status" aria-live="polite"></p>
        <div class="qr-nav-report"></div>
      </section>`
    this.form = root.querySelector('form')!
    this.codes = this.form.querySelector('[name="codes"]')!
    this.factor = this.form.querySelector('[name="factor"]')!
    this.start = this.form.querySelector('[name="start"]')!
    this.end = this.form.querySelector('[name="end"]')!
    this.status = root.querySelector('.qr-status')!
    this.report = root.querySelector('.qr-nav-report')!
    this.submit = this.form.querySelector('button')!
    const end = new Date()
    const start = new Date(end)
    start.setFullYear(start.getFullYear() - 3)
    const calendarDate = (date: Date) => `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`
    this.start.value = calendarDate(start)
    this.end.value = calendarDate(end)
    this.form.addEventListener('input', () => this.clearResult())
    this.form.addEventListener('submit', event => {
      event.preventDefault()
      void this.evaluate()
    })
  }

  open(context?: { code?: string; factor?: string }): void {
    if (context) {
      this.clearResult()
      if (context.code) this.codes.value = context.code
      if (context.factor) {
        this.selectedFactor = context.factor
        if (this.loaded) this.selectFactor()
      }
    }
    if (!this.loaded && !this.loading) void this.loadFactors()
  }

  private selectFactor(): void {
    if (!this.selectedFactor) return
    this.factor.value = this.selectedFactor
    if (!this.factor.value) this.status.textContent = '当前因子未出现在净值评价列表中，请重新选择。'
  }

  private async loadFactors(): Promise<void> {
    this.loading = true
    this.status.textContent = '正在读取因子列表…'
    try {
      const factors = await this.getFactors()
      this.factor.replaceChildren(new Option('选择因子', ''), ...factors.map(item =>
        new Option(`${item.display_name}（${item.name}）`, item.name)))
      this.loaded = true
      this.status.textContent = factors.length ? '' : '暂无可评价的基金因子。'
      this.factor.disabled = !factors.length
      this.submit.disabled = !factors.length
      this.selectFactor()
    } catch (error) {
      this.status.textContent = `因子列表加载失败。重新打开此页可重试。${error instanceof Error ? error.message : ''}`
    } finally {
      this.loading = false
    }
  }

  private clearResult(): void {
    this.requestId++
    this.report.replaceChildren()
    this.status.textContent = ''
    this.submit.disabled = this.factor.disabled
  }

  private async evaluate(): Promise<void> {
    const codes = [...new Set(this.codes.value.split(/[,，\s]+/).filter(Boolean))]
    this.clearResult()
    if (!codes.length || codes.some(code => !/^\d{6}$/.test(code))) {
      this.status.textContent = '基金池须填写六位数字代码。'
      return
    }
    if (this.start.value > this.end.value) {
      this.status.textContent = '开始日期不能晚于结束日期。'
      return
    }
    const id = this.requestId
    this.status.textContent = '正在计算净值评价…'
    this.submit.disabled = true
    try {
      const result = await fundQuantApi.evaluateFactor({
        factor_name: this.factor.value, fund_codes: codes,
        start_date: this.start.value, end_date: this.end.value,
      })
      if (id !== this.requestId) return
      if (!result.data.n_periods) {
        this.status.textContent = '有效样本期不足。请补充有同期净值的基金，或扩大评价区间。'
        return
      }
      this.renderReport(result.data)
      this.status.textContent = '评价完成。'
    } catch (error) {
      if (id === this.requestId) {
        this.status.textContent = `评价失败：${error instanceof Error ? error.message : '未知错误'}`
      }
    } finally {
      if (id === this.requestId) this.submit.disabled = false
    }
  }

  private renderReport(report: FactorEvaluationReport): void {
    const num = (value: number) => Number.isFinite(value) ? value.toFixed(4) : '—'
    const pct = (value: number) => Number.isFinite(value) ? `${(value * 100).toFixed(2)}%` : '—'
    const fields = [
      ['结论', report.verdict || '—'], ['评价区间', report.evaluation_period.join(' 至 ')],
      ['有效期数', report.n_periods], ['平均截面数', report.avg_n_stocks],
      ['Rank IC', num(report.rank_ic_mean)], ['IC IR', num(report.ic_ir)],
      ['IC 正向比例', pct(report.ic_positive_ratio)], ['多空收益差', pct(report.long_short_spread)],
      ['多空 t 统计', num(report.long_short_t_stat)], ['单调性', num(report.monotonicity_score)],
      ['因子换手率', pct(report.factor_turnover)], ['头部四分位换手', pct(report.top_quarter_turnover)],
      ['衰减半衰期', report.decay_half_life >= 0 ? `${report.decay_half_life} 期` : '—'],
      ['分组收益（低 → 高）', report.group_mean_returns.map(pct).join(' / ') || '—'],
      ['IC 衰减', report.ic_decay.map(num).join(' / ') || '—'],
    ]
    const grid = document.createElement('dl')
    grid.className = 'qr-metrics'
    for (const [label, value] of fields) {
      const item = document.createElement('div')
      const term = document.createElement('dt')
      const detail = document.createElement('dd')
      term.textContent = String(label)
      detail.textContent = String(value)
      item.append(term, detail)
      grid.append(item)
    }
    this.report.replaceChildren(grid)
  }
}
