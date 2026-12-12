import * as echarts from 'echarts'
import { PanelBase } from '../layout'
import { fundQuantApi } from '../api'
import { state } from '../state'
import { strategyParams } from '../strategyParams'
import { toast } from '../../toast'

export class PaperTradePanel extends PanelBase {
  private activeId: string | null = null
  private miniChart: echarts.ECharts | null = null

  constructor(private readonly openListedStrategies: () => void) {
    super({ id: 'paper-trade', title: '模拟交易', defaultGridPos: { x: 0, y: 6, w: 3, h: 1 } })
  }

  render(): HTMLElement {
    const el = document.createElement('div')
    el.className = 'panel-paper-trade'
    el.style.display = 'flex'
    el.style.flexDirection = 'column'
    el.innerHTML = `
      <div class="panel-header">
        <h3>模拟交易</h3>
        <div class="panel-toolbar">
          <button type="button" class="btn btn-sm btn-outline pt-listed">场内纸面账户</button>
          <button class="btn btn-sm btn-outline pt-refresh" title="刷新列表">🔄</button>
        </div>
      </div>
      <div style="font-size:11px;color:var(--text-secondary);padding:4px 8px;">场外按基金交易属性计价、确认与到账。场内 ETF 请使用场内纸面账户。</div>
      <div class="pt-body" style="display:flex;flex:1;overflow:hidden;">
        <div class="pt-left" style="width:200px;border-right:1px solid var(--border-light);display:flex;flex-direction:column;flex-shrink:0;">
          <div class="pt-start-area" style="padding:6px 8px;border-bottom:1px solid var(--border-light);">
            <select class="pt-strategy" style="width:100%;font-size:11px;padding:3px 4px;margin-bottom:4px;border:1px solid var(--border-color);border-radius:3px;background:var(--bg-primary);color:var(--text-primary);">
              <option value="">策略</option>
            </select>
            <select class="pt-fund" multiple style="width:100%;font-size:10px;height:50px;padding:2px;border:1px solid var(--border-color);border-radius:3px;background:var(--bg-primary);color:var(--text-primary);">
            </select>
            <input class="pt-capital" type="number" value="100000" style="width:100%;font-size:11px;padding:3px 4px;margin-bottom:4px;border:1px solid var(--border-color);border-radius:3px;background:var(--bg-primary);color:var(--text-primary);">
            <button class="btn btn-sm btn-primary pt-start-btn" style="width:100%;font-size:11px;">启动</button>
          </div>
          <div class="pt-list" style="flex:1;overflow-y:auto;padding:4px 0;">
            <div style="text-align:center;color:var(--text-tertiary);font-size:11px;padding:12px;">加载中...</div>
          </div>
        </div>
        <div class="pt-right" style="flex:1;display:flex;flex-direction:column;">
          <div class="pt-detail" style="flex:1;padding:8px 12px;overflow-y:auto;">
            <div class="pt-placeholder" style="text-align:center;color:var(--text-tertiary);font-size:12px;padding:20px;">
              选择一个会话查看详情
            </div>
          </div>
        </div>
      </div>`
    return el
  }

  protected afterMount(): void {
    this.loadStrategyOptions()
    this.loadFundOptions()
    state.on('fundPool', () => this.loadFundOptions())

    this.el?.querySelector('.pt-start-btn')?.addEventListener('click', () => this.startSession())
    this.el?.querySelector('.pt-refresh')?.addEventListener('click', () => this.refreshList())
    this.el?.querySelector('.pt-listed')?.addEventListener('click', this.openListedStrategies)

    this.refreshList()
  }

  private loadStrategyOptions(): void {
    const sel = this.el?.querySelector<HTMLSelectElement>('.pt-strategy')
    if (!sel) return
    try {
      fundQuantApi.getStrategyList().then(res => {
        const strategies = (res.data || []).filter(s => s.type === 'allocation')
        sel.innerHTML = `<option value="">策略</option>
          ${strategies.map(s => `<option value="${s.name}">${s.display_name || s.name}</option>`).join('')}`
      }).catch(() => {})
    } catch {}
  }

  private loadFundOptions(): void {
    const sel = this.el?.querySelector<HTMLSelectElement>('.pt-fund')
    if (!sel) return
    const pool = state.get('fundPool').filter(f => f.market_type === 'off_exchange')
    sel.innerHTML = pool.map(f =>
      `<option value="${f.fund_code}">${f.fund_name || f.fund_code}</option>`
    ).join('')
  }

  private async startSession(): Promise<void> {
    const strategyName = (this.el?.querySelector('.pt-strategy') as HTMLSelectElement)?.value
    const fundSel = this.el?.querySelector('.pt-fund') as HTMLSelectElement
    const fundCodes = fundSel ? Array.from(fundSel.selectedOptions).map(o => o.value) : []
    const capital = parseFloat((this.el?.querySelector('.pt-capital') as HTMLInputElement)?.value || '100000')

    if (!strategyName || !fundCodes.length) {
      toast.error('请选择策略和基金')
      return
    }

    try {
      const res = await fundQuantApi.paperTradeStart({
        strategy_name: strategyName, fund_codes: fundCodes, initial_capital: capital,
        params: strategyParams(strategyName),
      })
      this.activeId = res.data.paper_trade_id
      await this.refreshList()
      await this.loadDetail(this.activeId)
    } catch (error) { toast.error(error instanceof Error ? error.message : '启动模拟账户失败') }
  }

  private async refreshList(): Promise<void> {
    const listEl = this.el?.querySelector('.pt-list')
    if (!listEl) return
    try {
      const res = await fundQuantApi.paperTradeList()
      const sessions = res.data
      if (!sessions?.length) {
        listEl.innerHTML = '<div style="text-align:center;color:var(--text-tertiary);font-size:11px;padding:12px;">暂无会话，启动一个新会话</div>'
        return
      }
      listEl.innerHTML = sessions.map(s => `
        <div class="pt-list-item ${this.activeId === s.session_id ? 'pt-item-active' : ''}"
             data-id="${s.session_id}"
             style="padding:6px 8px;cursor:pointer;border-bottom:1px solid var(--border-light);font-size:11px;${this.activeId === s.session_id ? 'background:var(--bg-tertiary);border-left:2px solid var(--danger-color);' : ''}">
          <div style="display:flex;justify-content:space-between;">
            <span style="font-weight:600;">${s.strategy_name}</span>
            <span style="color:${s.status === 'running' ? 'var(--success-color)' : 'var(--text-tertiary)'}">${s.status === 'running' ? '●' : '○'}</span>
          </div>
          <div style="color:var(--text-secondary);font-size:10px;">
            ${s.days_run}d | 收益 ${(s.total_return * 100).toFixed(1)}% | ¥${(s.current_value || 0).toLocaleString()}
          </div>
        </div>
      `).join('')

      listEl.querySelectorAll('.pt-list-item').forEach(item => {
        item.addEventListener('click', () => {
          this.activeId = (item as HTMLElement).dataset.id || null
          this.loadDetail(this.activeId!)
          this.refreshList() // re-render to update active
        })
      })
    } catch { /* ignore */ }
  }

  private async loadDetail(id: string): Promise<void> {
    const detailEl = this.el?.querySelector('.pt-detail')
    if (!detailEl) return
    try {
      const res = await fundQuantApi.paperTradeStatus(id)
      const s = res.data
      detailEl.innerHTML = `
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:4px 12px;margin-bottom:8px;">
          <div><span style="font-size:11px;color:var(--text-secondary);">可用现金</span><span style="font-size:14px;font-weight:600;margin-left:8px;">¥${(s.cash || 0).toLocaleString()}</span></div>
          <div><span style="font-size:11px;color:var(--text-secondary);">赎回待到账</span><span style="font-size:14px;font-weight:600;margin-left:8px;">¥${(s.pending_redemptions || 0).toLocaleString()}</span></div>
          <div><span style="font-size:11px;color:var(--text-secondary);">应收现金红利</span><span style="font-size:14px;font-weight:600;margin-left:8px;">¥${s.pending_dividends.toLocaleString()}</span></div>
          <div><span style="font-size:11px;color:var(--text-secondary);">持仓</span><span style="font-size:14px;font-weight:600;margin-left:8px;">${Object.keys(s.positions || {}).length} 只</span></div>
          <div><span style="font-size:11px;color:var(--text-secondary);">待确认</span><span style="font-size:14px;font-weight:600;margin-left:8px;color:${(s.pending_orders?.length || 0) > 0 ? 'var(--warning-color)' : 'inherit'}">${s.pending_orders?.length || 0}</span></div>
          <div><span style="font-size:11px;color:var(--text-secondary);">最后运行</span><span style="font-size:12px;font-weight:600;margin-left:8px;">${s.last_run_date || '-'}</span></div>
        </div>
        <div style="font-size:11px;font-weight:600;color:var(--text-secondary);margin-bottom:4px;">持仓明细</div>
        <table style="width:100%;font-size:11px;margin-bottom:8px;border-collapse:collapse;">
          <thead><tr><th style="text-align:left;padding:2px 4px;color:var(--text-secondary);border-bottom:1px solid var(--border-light);">基金</th>
            <th style="text-align:right;padding:2px 4px;color:var(--text-secondary);border-bottom:1px solid var(--border-light);">份额</th></tr></thead>
          <tbody>${Object.entries(s.positions || {}).map(([code, shares]) => `
            <tr><td style="padding:2px 4px;border-bottom:1px solid var(--border-light);">${code}</td>
            <td style="text-align:right;padding:2px 4px;border-bottom:1px solid var(--border-light);">${(shares as number).toFixed(0)}</td></tr>
          `).join('')}</tbody>
        </table>
        <div style="display:flex;gap:4px;margin-bottom:6px;">
          <button class="btn btn-sm btn-primary pt-step-btn">▶ 单步运行</button>
          <button class="btn btn-sm btn-outline pt-stop-btn">⏹ 停止</button>
          ${s.status === 'running' ? '<button type="button" class="btn btn-sm btn-outline pt-dividends">更新分红</button>' : ''}
        </div>
        <div class="pt-mini-chart" style="height:60px;"></div>`

      const decisionEl = document.createElement('div')
      decisionEl.style.cssText = 'font-size:11px;color:var(--text-secondary);margin-bottom:6px'
      const missing = s.equity_curve.at(-1)?.missing_nav ?? []
      decisionEl.textContent = missing.length
        ? `等待净值：${missing.join('、')}。已有委托继续处理，组合暂缓生成信号。`
        : s.last_run_date
          ? (s.last_decisions.length ? s.last_decisions.map(d =>
            `${d.symbol} ${d.status === 'pending' ? '待确认' : '未提交：' + d.reason}`).join('；') : '本交易日没有新信号')
          : '等待第一个可用交易日'
      detailEl.prepend(decisionEl)
      const dividend = s.dividend_log.at(-1)
      if (s.missing_dividend_coverage.length || dividend) {
        const summary = document.createElement('div')
        summary.style.cssText = decisionEl.style.cssText
        const paid = dividend?.payment_date ? `，发放日 ${dividend.payment_date}` : '，发放日待确认'
        summary.textContent = [
          s.missing_dividend_coverage.length ? `现金分红历史覆盖不足：${s.missing_dividend_coverage.join('、')}` : '',
          dividend ? `最近分红：${dividend.date} ${dividend.symbol} ¥${dividend.amount.toFixed(2)}${paid}` : '',
        ].filter(Boolean).join('。')
        decisionEl.after(summary)
      }
      if (s.nav_audit_from || s.last_run_date) {
        const audit = document.createElement('div')
        audit.style.cssText = decisionEl.style.cssText
        const corrections = s.nav_corrections || []
        const lastCorrection = corrections[corrections.length - 1]
        const coverage = s.nav_audit_from ? `净值核对起始日 ${s.nav_audit_from}` : '旧记录缺少费率快照，暂无法重算'
        audit.textContent = lastCorrection
          ? `${coverage} · 已重算 ${corrections.length} 次 · 最近影响自 ${lastCorrection.affected_from} · 保留原账本`
          : coverage
        decisionEl.after(audit)
      }
      if (Object.keys(s.params).length) {
        const frozen = document.createElement('details')
        const summary = document.createElement('summary')
        summary.textContent = '本账户冻结的策略参数'
        const values = document.createElement('pre')
        values.textContent = JSON.stringify(s.params, null, 2)
        frozen.append(summary, values)
        decisionEl.after(frozen)
      }
      if (s.trade_log.length) {
        const trades = document.createElement('div')
        trades.style.cssText = 'font-size:11px;color:var(--text-secondary);margin-bottom:6px'
        const last = s.trade_log[s.trade_log.length - 1]
        const pricing = last.pricing_date ? `，计价日 ${last.pricing_date}` : ''
        const unknownAge = last.redemption_lots?.some(lot => lot.confirmed_date === null)
        trades.textContent = `最近确认：${last.date} ${last.symbol} ${last.action === 'sell' ? '卖出' : '买入'} ${last.volume.toFixed(2)} 份，净值 ${last.price.toFixed(4)}${pricing}，费用 ${(last.fee ?? 0).toFixed(2)} 元${unknownAge ? '（部分持有期未知，按 0 天估算）' : ''}`
        decisionEl.after(trades)
      }
      detailEl.querySelector('.pt-step-btn')?.addEventListener('click', () => this.stepRun())
      detailEl.querySelector('.pt-stop-btn')?.addEventListener('click', () => this.stopSession())
      const dividendButton = detailEl.querySelector<HTMLButtonElement>('.pt-dividends')
      dividendButton?.addEventListener('click', async () => {
        dividendButton.disabled = true
        try {
          const years = Math.min(30, Math.max(1, new Date().getFullYear() - Number(s.created_at.slice(0, 4)) + 1))
          const result = await fundQuantApi.collectNavData(s.fund_codes, years, true)
          const failed = result.data.filter(row => row.dividend_status !== 'ok')
          if (failed.length) toast.error(`分红数据更新失败：${failed.map(row => row.fund_code).join('、')}`)
          if (failed.length < result.data.length) await fundQuantApi.paperTradeRun(id, true)
          if (this.activeId === id) await this.loadDetail(id)
          await this.refreshList()
        } catch (error) {
          toast.error(error instanceof Error ? error.message : '分红数据更新失败')
        } finally {
          dividendButton.disabled = false
        }
      })

      const miniEl = detailEl.querySelector<HTMLElement>('.pt-mini-chart')
      if (miniEl && s.equity_curve?.length >= 2) {
        this.renderMiniChart(miniEl, s.equity_curve)
      }
    } catch { /* ignore */ }
  }

  private async stepRun(): Promise<void> {
    if (!this.activeId) return
    try {
      const result = await fundQuantApi.paperTradeRun(this.activeId)
      if (result.data.message !== '已运行') toast.info(result.data.message)
      this.loadDetail(this.activeId)
      this.refreshList()
    } catch (error) { toast.error(error instanceof Error ? error.message : '模拟运行失败') }
  }

  private async stopSession(): Promise<void> {
    if (!this.activeId) return
    try {
      await fundQuantApi.paperTradeStop(this.activeId)
      this.loadDetail(this.activeId)
      this.refreshList()
    } catch {}
  }

  private renderMiniChart(chartEl: HTMLElement, equity: { date?: string; equity?: number; cash?: number }[]): void {
    this.miniChart?.dispose()
    this.miniChart = echarts.init(chartEl)
    const values = equity.map(e => e.equity || 0)
    const base = values[0] || 1
    const pct = values.map(v => ((v - base) / base * 100))

    this.miniChart.setOption({
      grid: { left: 2, right: 2, top: 2, bottom: 2 },
      xAxis: { show: false, type: 'category', data: equity.map(() => '') },
      yAxis: { show: false },
      series: [{
        type: 'line', data: pct, smooth: true,
        lineStyle: { color: '#3b82f6', width: 1.5 },
        areaStyle: { color: 'rgba(59,130,246,0.15)' },
        symbol: 'none',
      }],
    })
  }

  async refresh(): Promise<void> {
    this.refreshList()
    this.loadFundOptions()
  }

  destroy(): void {
    this.miniChart?.dispose()
    super.destroy()
  }

  onActivated(): void {
    this.miniChart?.resize()
  }
}
