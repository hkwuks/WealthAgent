import { FundQuantDashboard } from './fundQuant'
import { GoldTradingUI } from './goldTradingUI'
import type { ResearchContext } from './quantResearch/context'
import { StrategyWorkbench } from './quantResearch/workbench'

type View = 'funds' | 'portfolio' | 'futures'

export class FundQuantUI {
  private dashboard!: FundQuantDashboard
  private gold?: GoldTradingUI
  private portfolio?: StrategyWorkbench
  private container!: HTMLDivElement
  private current: View = 'funds'
  private active = false

  init(container: HTMLDivElement, openResearch: (context: ResearchContext) => void) {
    this.container = container
    container.classList.add('fq-workspace')
    container.innerHTML = `
      <div class="qr-heading">
        <h2>基金量化</h2>
        <nav class="qr-tabs" aria-label="基金量化页面">
          <button type="button" class="btn btn-outline" data-quant-view="funds" aria-controls="fq-funds">基金看板</button>
          <button type="button" class="btn btn-outline" data-quant-view="portfolio" aria-controls="fq-portfolio">多资产组合 · 含黄金 ETF</button>
          <button type="button" class="btn btn-outline" data-quant-view="futures" aria-controls="fq-futures">黄金期货与柜台</button>
        </nav>
      </div>
      <div id="fq-funds" data-quant-panel="funds" hidden></div>
      <div id="fq-portfolio" data-quant-panel="portfolio" hidden>
        <p class="qr-description">场内 ETF 可单独模拟或组合配置。选择内置策略或量化研究中保存的版本，查看信号、回测和零元跟踪。</p>
        <div data-listed-workbench></div>
      </div>
      <div id="fq-futures" data-quant-panel="futures" hidden></div>`
    for (const tab of container.querySelectorAll<HTMLButtonElement>('[data-quant-view]')) {
      tab.onclick = () => this.select(tab.dataset.quantView as View)
    }
    if (Number(localStorage.getItem('gold_signal_auto_interval')) > 0) this.futures()
    this.dashboard = new FundQuantDashboard(openResearch)
    this.dashboard.init(container.querySelector('#fq-funds')!, () => {
      this.select('portfolio')
      container.querySelector<HTMLButtonElement>('[data-quant-view="portfolio"]')!.focus()
    })
  }

  private futures(): GoldTradingUI {
    if (!this.gold) {
      this.gold = new GoldTradingUI()
      this.gold.init(this.container.querySelector('#fq-futures')!)
    }
    return this.gold
  }

  private select(view: View) {
    if (this.active && this.current === view) return
    this.onDeactivated()
    this.current = view
    this.onActivated()
  }

  onActivated() {
    if (this.active) return
    this.active = true
    for (const tab of this.container.querySelectorAll<HTMLButtonElement>('[data-quant-view]')) {
      const selected = tab.dataset.quantView === this.current
      tab.classList.toggle('active', selected)
      tab.setAttribute('aria-pressed', String(selected))
    }
    for (const panel of this.container.querySelectorAll<HTMLElement>('[data-quant-panel]')) {
      panel.hidden = panel.dataset.quantPanel !== this.current
    }
    if (this.current === 'funds') {
      this.dashboard.onActivated()
    } else if (this.current === 'portfolio') {
      this.portfolio ??= new StrategyWorkbench(this.container.querySelector('[data-listed-workbench]')!, true)
      void this.portfolio.load()
    } else {
      this.futures().onActivated()
    }
  }

  onDeactivated() {
    if (!this.active) return
    this.active = false
    if (this.current === 'funds') this.dashboard.onDeactivated()
    if (this.current === 'futures') this.gold?.onDeactivated()
  }

  destroy() {
    this.onDeactivated()
    this.dashboard.destroy()
    this.gold?.destroy()
  }
}
