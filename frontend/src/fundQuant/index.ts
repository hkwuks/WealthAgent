/**
 * FundQuant 主入口 — 面板式仪表盘
 *
 * 集成 LayoutManager 与各 Panel，提供生命周期管理。
 */

import { state } from './state'
import { LayoutManager, type DashboardView } from './layout'
import { fundQuantApi } from './api'
import { KPIBar } from './panels/KPIBar'
import { NavChart } from './panels/NavChart'
import { SignalList } from './panels/SignalList'
import { StrategyConfig } from './panels/StrategyConfig'
import { StrategyDetail } from './panels/StrategyDetail'
import { FundRanking } from './panels/FundRanking'
import { MonthlyReturns } from './panels/MonthlyReturns'
import { Attribution } from './panels/Attribution'
import { DetailPanel } from './panels/DetailPanel'
import { PaperTradePanel } from './panels/PaperTradePanel'
import { StrategyBacktest } from './panels/StrategyBacktest'
import { ResearchPanel } from './research-panel'
import { fundManager } from '../fundManager'
import type { ResearchContext } from '../quantResearch/context'

export class FundQuantDashboard {
  private layout: LayoutManager | null = null
  private refreshTimer: ReturnType<typeof setInterval> | null = null
  private researchPanel: ResearchPanel | null = null
  private poolReady?: Promise<void>
  private active?: DashboardView
  private navPreloaded = false
  private empty!: HTMLElement

  constructor(private readonly openResearch: (context: ResearchContext) => void) {}

  init(container: HTMLElement, openListedStrategies: () => void): void {
    const grid = document.createElement('div')
    grid.className = 'fq-dashboard-grid'
    container.innerHTML = ''
    this.empty = document.createElement('section')
    this.empty.className = 'qr-card'
    this.empty.hidden = true
    this.empty.innerHTML = `<h3>基金池还没有基金</h3>
      <p class="fq-note">添加基金后可查看净值、策略分配和信号。场内 ETF 组合也可以直接配置。</p>
      <div class="fq-choices"><button type="button">去基金管理</button><button type="button">配置场内组合</button></div>`
    const [manage, listed] = this.empty.querySelectorAll('button')
    manage.onclick = () => document.querySelector<HTMLButtonElement>('.tab-button[data-tab="fund-manager"]')?.click()
    listed.onclick = openListedStrategies
    container.append(this.empty, grid)
    this.layout = new LayoutManager(grid)

    this.layout.register('strategies', new StrategyConfig(), new StrategyDetail(),
      new StrategyBacktest(openListedStrategies), new SignalList())
    this.layout.register('analysis', new KPIBar(), new NavChart(), new MonthlyReturns(),
      new FundRanking(), new DetailPanel(), new Attribution())
    this.layout.register('funds', new PaperTradePanel())

    // L3 研究区容器（在 grid 下方）
    const researchContainer = document.createElement('div')
    researchContainer.className = 'fq-research-container'
    container.appendChild(researchContainer)
    this.researchPanel = new ResearchPanel(this.openResearch)
    this.researchPanel.init(researchContainer)


  }

  /** 当 tab 切换到基金量化时调用 */
  onActivated(view: DashboardView): void {
    this.active = view
    this.poolReady ??= this.loadFundPool().catch(console.error)
    void this.poolReady.then(async () => {
      if (this.active !== view) return
      this.publishFundPool()
      const empty = !state.get('fundPool').length
      this.empty.hidden = !empty || view === 'funds'
      if (empty && view === 'strategies') return
      this.layout?.activate(view)
      this.researchPanel?.onActivated()
      const codes = state.get('fundPool').map(f => f.fund_code)
      if (view === 'strategies' && !this.navPreloaded && codes.length) {
        this.navPreloaded = true
        void fundQuantApi.collectNavData(codes, 5).then(() => {
          if (this.active === view) void this.layout?.refreshAll()
        }).catch(() => { this.navPreloaded = false })
      }
      await this.layout?.refreshAll()
      if (this.active === view && view !== 'analysis' && !this.refreshTimer) {
        this.refreshTimer = setInterval(() => this.layout?.refreshAll(), 30000)
      }
    })
  }

  onDeactivated(): void {
    this.active = undefined
    this.stopRefreshTimer()
    this.layout?.deactivate()
    state.set('researchPanel', { ...state.get('researchPanel'), visible: false })
  }

  private stopRefreshTimer(): void {
    if (this.refreshTimer) {
      clearInterval(this.refreshTimer)
      this.refreshTimer = null
    }
  }

  private async loadFundPool(): Promise<void> {
    await fundManager.init()
    void fundManager.whenTradingProfilesReady().then(changed => {
      if (changed) this.publishFundPool()
    }).catch(console.error)
  }

  private publishFundPool(): void {
    const funds = fundManager.getFunds()
    state.set('fundPool', funds.map(f => ({
      fund_code: f.fund_code,
      fund_name: f.fund_name || '',
      fund_type: f.fund_type || '',
      market_type: f.market_type || 'unknown',
      trade_mode: f.trade_mode,
      subscription_confirm_days: f.subscription_confirm_days,
      redemption_confirm_days: f.redemption_confirm_days,
      cash_arrival_days: f.cash_arrival_days,
      purchase_channel: f.purchase_channel,
      trading_profile_source: f.trading_profile_source,
      trading_profile_confidence: f.trading_profile_confidence,
      trading_profile_needs_confirmation: f.trading_profile_needs_confirmation,
    })))
    if (!funds.some(f => f.fund_code === state.get('selectedFund'))) {
      state.set('selectedFund', funds[0]?.fund_code ?? null)
    }
  }

  destroy(): void {
    this.onDeactivated()
    this.researchPanel?.destroy()
    this.layout?.destroy()
  }
}
