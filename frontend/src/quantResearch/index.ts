import { fundQuantApi, type FactorMeta } from '../fundQuant/api'
import { toast } from '../toast'
import type { ResearchContext } from './context'
import { FactorResearchPanel, type ResearchDefinition } from './daily'
import { FactorLibrary } from './library'
import { NavEvaluation } from './nav-evaluation'
import { StrategyWorkbench } from './workbench'
import './research.css'

type View = ResearchContext['view'] | 'library' | 'workbench' | 'gold'

export class QuantResearchUI {
  private readonly tabs: HTMLButtonElement[]
  private readonly dailyRoot: HTMLElement
  private readonly nav: NavEvaluation
  private readonly library: FactorLibrary
  private daily?: FactorResearchPanel
  private workbench?: StrategyWorkbench
  private fundFactors?: Promise<FactorMeta[]>
  private current: View = 'daily'
  private selectionId = 0

  constructor(private readonly root: HTMLElement, private readonly openGold: (root: HTMLElement) => void) {
    root.innerHTML = `
      <div class="quant-research">
        <div class="qr-heading">
          <h2>量化研究</h2>
          <nav class="qr-tabs" aria-label="量化研究页面">
            <button type="button" class="btn btn-outline" data-research-view="daily" aria-controls="qr-daily">ETF / A 股日线</button>
            <button type="button" class="btn btn-outline" data-research-view="nav" aria-controls="qr-nav">基金净值评价</button>
            <button type="button" class="btn btn-outline" data-research-view="library" aria-controls="qr-library">因子库</button>
            <button type="button" class="btn btn-outline" data-research-view="workbench" aria-controls="qr-workbench">策略与方法</button>
            <button type="button" class="btn btn-outline" data-research-view="gold" aria-controls="qr-gold">黄金期货研究</button>
          </nav>
        </div>
        <div id="qr-gold" data-research-panel="gold" hidden></div>
        <div id="qr-daily" data-research-panel="daily" hidden></div>
        <div id="qr-nav" data-research-panel="nav" hidden></div>
        <div id="qr-library" data-research-panel="library" hidden></div>
        <div id="qr-workbench" data-research-panel="workbench" hidden></div>
      </div>`
    this.tabs = [...root.querySelectorAll<HTMLButtonElement>('[data-research-view]')]
    for (const tab of this.tabs) {
      tab.addEventListener('click', () => this.select(tab.dataset.researchView as View))
    }
    this.dailyRoot = root.querySelector('#qr-daily')!
    this.nav = new NavEvaluation(root.querySelector('#qr-nav')!, this.getFundFactors)
    this.library = new FactorLibrary(root.querySelector('#qr-library')!, this.getFundFactors,
      context => this.open(context), factor => this.openSaved(factor))
  }

  onActivated(): void {
    this.select(this.current)
  }

  open(context: ResearchContext): void {
    this.select(context.view)
    if (context.view === 'nav') {
      this.nav.open(context)
      return
    }
    const daily = this.daily!
    daily.open({ code: context.code })
    if (!context.factor) return
    const id = this.selectionId
    const name = context.factor
    void this.getFundFactors().then(factors => {
      if (id !== this.selectionId) return
      const factor = factors.find(item => item.name === name)
      if (!factor) {
        toast.error('当前因子没有可用的日线定义。')
        return
      }
      daily.open({ code: context.code, factor: {
        label: context.label ?? factor.display_name,
        formula: `registered:${name}`,
        mode: 'rank',
        direction: factor.direction,
        threshold: 0,
      } })
    }).catch(() => {
      if (id === this.selectionId) toast.error('未能读取因子定义，请重新打开。')
    })
  }

  private openSaved(factor: ResearchDefinition): void {
    this.select('daily')
    this.daily!.open({ factor })
  }

  private readonly getFundFactors = (): Promise<FactorMeta[]> => {
    this.fundFactors ??= fundQuantApi.getFactorList().then(result => {
      if (!result.success) throw new Error('未能读取基金因子目录')
      return result.data
    }).catch(error => {
      this.fundFactors = undefined
      throw error
    })
    return this.fundFactors
  }

  private select(view: View): void {
    this.current = view
    this.selectionId++
    for (const tab of this.tabs) {
      const active = tab.dataset.researchView === view
      tab.classList.toggle('active', active)
      tab.setAttribute('aria-pressed', String(active))
    }
    for (const panel of this.root.querySelectorAll<HTMLElement>('[data-research-panel]')) {
      panel.hidden = panel.dataset.researchPanel !== view
    }
    if (view === 'daily') this.daily ??= new FactorResearchPanel(this.dailyRoot)
    if (view === 'nav') this.nav.open()
    if (view === 'gold') this.openGold(this.root.querySelector('#qr-gold')!)
    if (view === 'library') void this.library.load()
    if (view === 'workbench') {
      this.workbench ??= new StrategyWorkbench(this.root.querySelector('#qr-workbench')!)
      void this.workbench.load()
    }
  }
}
