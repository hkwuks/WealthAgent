/**
 * FundQuant 主入口 — 面板式仪表盘
 *
 * 集成 LayoutManager 与各 Panel，提供生命周期管理。
 */

import { state } from './state'
import { LayoutManager } from './layout'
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
import { StrategyWorkbench } from '../quantResearch/workbench'

export class FundQuantDashboard {
  private layout: LayoutManager | null = null
  private refreshTimer: ReturnType<typeof setInterval> | null = null
  private researchPanel: ResearchPanel | null = null
  private poolReady?: Promise<void>
  private active = false
  private navPreloaded = false

  constructor(private readonly openResearch: (context: ResearchContext) => void) {}

  init(container: HTMLElement): void {
    const grid = document.createElement('div')
    grid.className = 'fq-dashboard-grid'
    container.innerHTML = ''
    container.appendChild(grid)
    this.layout = new LayoutManager(grid)

    const listed = document.createElement('dialog')
    listed.className = 'qr-listed-dialog'
    listed.setAttribute('aria-label', '场内组合策略')
    listed.innerHTML = `
      <form method="dialog" class="qr-listed-header">
        <h2>研究策略模拟、回测与跟踪</h2>
        <button type="submit" class="btn btn-outline">关闭</button>
      </form>
      <div data-listed-workbench></div>`
    container.appendChild(listed)
    let workbench: StrategyWorkbench | undefined
    const openListedStrategies = () => {
      if (!listed.open) listed.showModal()
      workbench ??= new StrategyWorkbench(listed.querySelector('[data-listed-workbench]')!, true)
      void workbench.load()
    }

    // 注册面板
    this.layout.register(new KPIBar())
    this.layout.register(new NavChart())
    // 信号列表与策略配置是两个独立功能：前者逐条展示引擎信号，
    // 后者让用户选策略并配置基准资金，点选后由「策略详情」展开。
    this.layout.register(new SignalList())
    this.layout.register(new FundRanking())
    this.layout.register(new MonthlyReturns())
    this.layout.register(new Attribution())
    this.layout.register(new DetailPanel())
    this.layout.register(new PaperTradePanel(openListedStrategies))
    this.layout.register(new StrategyConfig())
    this.layout.register(new StrategyDetail())
    this.layout.register(new StrategyBacktest(openListedStrategies))

    // L3 研究区容器（在 grid 下方）
    const researchContainer = document.createElement('div')
    researchContainer.className = 'fq-research-container'
    container.appendChild(researchContainer)
    this.researchPanel = new ResearchPanel(this.openResearch)
    this.researchPanel.init(researchContainer)

    this.poolReady = this.loadFundPool().catch(console.error)
  }

  /** 当 tab 切换到基金量化时调用 */
  onActivated(): void {
    this.active = true
    this.layout?.activateAll()
    this.researchPanel?.onActivated()
    void this.poolReady?.then(() => {
      if (!this.active) return
      this.publishFundPool()
      this.startRefreshTimer()
      this.layout?.refreshAll()
      const codes = state.get('fundPool').map(f => f.fund_code)
      if (!this.navPreloaded && codes.length) {
        this.navPreloaded = true
        void fundQuantApi.collectNavData(codes, 5).catch(() => {})
      }
    })
  }

  /** 当 tab 切离基金量化时调用 */
  onDeactivated(): void {
    this.active = false
    this.stopRefreshTimer()
  }

  private startRefreshTimer(): void {
    this.stopRefreshTimer()
    this.refreshTimer = setInterval(() => this.layout?.refreshAll(), 30000)
  }

  private stopRefreshTimer(): void {
    if (this.refreshTimer) {
      clearInterval(this.refreshTimer)
      this.refreshTimer = null
    }
  }

  private async loadFundPool(): Promise<void> {
    await fundManager.init()
    this.publishFundPool()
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
    if (funds.length > 0 && !state.get('selectedFund')) {
      state.set('selectedFund', funds[0].fund_code)
    }
  }

  destroy(): void {
    this.onDeactivated()
    this.researchPanel?.destroy()
    this.layout?.destroy()
  }
}
