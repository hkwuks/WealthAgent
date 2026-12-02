import { state, type SignalSummary } from './state'
import { FactorExposure } from './panels/FactorExposure'
import { fundResearchContext, type ResearchContext } from '../quantResearch/context'

export class ResearchPanel {
  private panel!: HTMLElement
  private readonly exposure: FactorExposure
  private readonly researchFund: (code: string, factor?: string, label?: string) => void
  private unsub?: () => void

  constructor(openResearch: (context: ResearchContext) => void) {
    this.researchFund = (code, factor, label) => {
      const fund = state.get('fundPool').find(item => item.fund_code === code)
      openResearch(fundResearchContext(code, fund?.market_type, factor, label))
    }
    this.exposure = new FactorExposure(this.researchFund)
  }

  init(container: HTMLElement): void {
    container.innerHTML = `
      <section class="research-panel" hidden aria-label="持仓因子暴露">
        <div class="research-header">
          <strong>策略暴露</strong>
          <div class="research-info">
            <span class="research-fund-name"></span>
            <span class="research-signal-info"></span>
          </div>
          <button type="button" class="btn btn-sm btn-outline research-open">前往因子研究</button>
          <button type="button" class="btn btn-sm btn-ghost research-close" aria-label="关闭策略暴露">✕</button>
        </div>
        <div class="research-body"></div>
      </section>`
    this.panel = container.querySelector('.research-panel')!
    this.panel.querySelector('.research-open')!.addEventListener('click', () => {
      const code = state.get('researchPanel').fundCode
      if (code) this.researchFund(code)
    })
    this.panel.querySelector('.research-close')!.addEventListener('click', () => {
      state.set('researchPanel', { ...state.get('researchPanel'), visible: false })
    })
    this.unsub = state.on('researchPanel', () => {
      const { visible, fundCode, signal } = state.get('researchPanel')
      if (visible && fundCode) this.show(fundCode, signal)
      else this.panel.hidden = true
    })
  }

  private show(code: string, signal?: SignalSummary | null): void {
    if (!this.panel.querySelector('.fx-root')) {
      this.exposure.init(this.panel.querySelector('.research-body')!)
    }
    const fundName = state.get('fundPool').find(item => item.fund_code === code)?.fund_name
    this.panel.querySelector('.research-fund-name')!.textContent = fundName || code
    const labels = { buy: '↑ 买入', sell: '↓ 卖出', hold: '→ 持有' }
    this.panel.querySelector('.research-signal-info')!.textContent = signal
      ? `${labels[signal.direction]}  ${(signal.confidence * 100).toFixed(0)}%  ${signal.strategy_name || ''}`
      : ''
    this.panel.hidden = false
    this.exposure.show(code)
    this.panel.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
  }

  destroy(): void {
    this.exposure.destroy()
    this.unsub?.()
  }

  onActivated(): void {
    if (!this.panel.hidden) this.exposure.onActivated()
  }
}
