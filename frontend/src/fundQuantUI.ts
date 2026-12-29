import { FundQuantDashboard } from './fundQuant'
import { GoldTradingUI } from './goldTradingUI'
import type { ResearchContext } from './quantResearch/context'
import { StrategyWorkbench } from './quantResearch/workbench'
import { PortfolioOverview } from './fundQuant/overview'
import './fundQuant/workspace.css'

const views = {
  overview: '投资总览', portfolio: '组合管理', strategies: '策略管理', trading: '模拟交易', analysis: '收益与风险分析',
}
type View = keyof typeof views
type Desk = 'listed' | 'funds' | 'futures'

export class FundQuantUI {
  private dashboard!: FundQuantDashboard
  private overview!: PortfolioOverview
  private gold?: GoldTradingUI
  private portfolio?: StrategyWorkbench
  private container!: HTMLDivElement
  private current: View = 'overview'
  private desk: Desk = 'listed'
  private active = false

  init(container: HTMLDivElement, openResearch: (context: ResearchContext) => void) {
    this.container = container
    container.classList.add('fq-workspace')
    container.innerHTML = `
      <nav class="fq-nav" aria-label="基金量化页面">
        ${Object.entries(views).map(([id, title]) => `<button type="button" data-quant-view="${id}">${title}</button>`).join('')}
      </nav>
      <nav class="fq-desks" aria-label="模拟账户类型" hidden>
        <button type="button" data-desk="listed">场内组合跟踪</button>
        <button type="button" data-desk="funds">基金模拟账户</button>
        <button type="button" data-desk="futures">黄金期货与柜台</button>
      </nav>
      <div data-quant-panel="overview" hidden></div>
      <div data-quant-panel="portfolio listed" hidden></div>
      <div data-quant-panel="strategies analysis funds" hidden></div>
      <div data-quant-panel="futures" hidden></div>`
    for (const tab of container.querySelectorAll<HTMLButtonElement>('[data-quant-view]')) {
      tab.onclick = () => this.select(tab.dataset.quantView as View)
    }
    for (const tab of container.querySelectorAll<HTMLButtonElement>('[data-desk]')) {
      tab.onclick = () => this.select('trading', tab.dataset.desk as Desk)
    }
    this.overview = new PortfolioOverview(this.panel('overview'), (id, track) => {
      this.select(track ? 'trading' : 'portfolio', 'listed', id)
    })
    this.dashboard = new FundQuantDashboard(openResearch)
    this.dashboard.init(this.panel('funds'), () => this.select('portfolio'))
    if (Number(localStorage.getItem('gold_signal_auto_interval')) > 0) this.futures()
  }

  private panel(key: string): HTMLDivElement {
    return this.container.querySelector(`[data-quant-panel~="${key}"]`)!
  }

  private futures(): GoldTradingUI {
    if (!this.gold) {
      this.gold = new GoldTradingUI()
      this.gold.init(this.panel('futures'))
    }
    return this.gold
  }

  openGoldResearch(root: HTMLElement) {
    this.futures().openResearch(root)
  }

  private select(view: View, desk = this.desk, id?: string) {
    if (this.active && this.current === view && this.desk === desk) return
    this.onDeactivated()
    this.current = view
    this.desk = desk
    this.onActivated(id)
  }

  onActivated(id?: string) {
    if (this.active) return
    this.active = true
    const key = this.current === 'trading' ? this.desk : this.current
    this.container.querySelector<HTMLElement>('.fq-desks')!.hidden = this.current !== 'trading'
    for (const tab of this.container.querySelectorAll<HTMLButtonElement>('[data-quant-view], [data-desk]')) {
      tab.setAttribute('aria-pressed', String(tab.dataset.quantView === this.current || tab.dataset.desk === key))
    }
    for (const panel of this.container.querySelectorAll<HTMLElement>('[data-quant-panel]')) {
      panel.hidden = !panel.dataset.quantPanel!.split(' ').includes(key)
    }
    if (key === 'overview') void this.overview.load()
    else if (key === 'portfolio' || key === 'listed') {
      this.portfolio ??= new StrategyWorkbench(this.panel('portfolio'), true, trackId => {
        if (this.active && this.current === 'portfolio') this.select('trading', 'listed', trackId)
      })
      this.portfolio.openPage(key === 'listed', () => this.select('portfolio'), id)
    } else if (key === 'futures') this.futures().onActivated()
    else this.dashboard.onActivated(key)
  }

  onDeactivated() {
    if (!this.active) return
    this.active = false
    this.dashboard.onDeactivated()
    this.overview.hide()
    if (this.current === 'trading' && this.desk === 'futures') this.gold?.onDeactivated()
  }

  destroy() {
    this.onDeactivated()
    this.dashboard.destroy()
    this.gold?.destroy()
  }
}
