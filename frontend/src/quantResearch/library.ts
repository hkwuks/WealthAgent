import { fundQuantApi, type FactorMeta } from '../fundQuant/api'
import type { ResearchContext } from './context'
import { getResearchFactors, type ResearchDefinition } from './daily'

export class FactorLibrary {
  private readonly builtIn: HTMLElement
  private readonly personal: HTMLElement

  constructor(
    root: HTMLElement,
    private readonly getFundFactors: () => Promise<FactorMeta[]>,
    private readonly open: (context: ResearchContext) => void,
    private readonly openSaved: (factor: ResearchDefinition) => void,
  ) {
    root.innerHTML = `
      <div class="qr-library">
        <section class="qr-card">
          <h2>内置因子</h2>
          <div data-library="built-in"></div>
        </section>
        <section class="qr-card">
          <h2>我的因子</h2>
          <div data-library="personal"></div>
        </section>
      </div>`
    this.builtIn = root.querySelector('[data-library="built-in"]')!
    this.personal = root.querySelector('[data-library="personal"]')!
  }

  async load(): Promise<void> {
    this.builtIn.textContent = this.personal.textContent = '加载中…'
    const [funds, gold, personal] = await Promise.allSettled([
      this.getFundFactors(), fundQuantApi.getFactorList('gold'), getResearchFactors(),
    ])
    const fundsSection = document.createElement('div')
    const goldSection = document.createElement('div')
    const fundsHeading = document.createElement('h3')
    const goldHeading = document.createElement('h3')
    fundsHeading.textContent = '基金'
    goldHeading.textContent = '黄金'
    fundsSection.append(fundsHeading)
    goldSection.append(goldHeading)
    if (funds.status === 'fulfilled' && funds.value.length) {
      fundsSection.append(this.list(funds.value.map(factor => {
        const daily = factor.name.startsWith('tech_')
        return {
          name: factor.display_name,
          detail: factor.name,
          button: daily ? '日线研究' : '净值评价',
          action: () => this.open(daily
            ? { view: 'daily', factor: factor.name, label: factor.display_name }
            : { view: 'nav', factor: factor.name }),
        }
      })))
    } else {
      fundsSection.append(funds.status === 'fulfilled' ? '暂无已注册基金因子。' : '基金因子读取失败。')
    }
    if (gold.status === 'fulfilled' && gold.value.success && gold.value.data.length) {
      goldSection.append(this.list(gold.value.data.map(factor => ({
        name: factor.display_name, detail: factor.name,
      }))))
    } else {
      goldSection.append(gold.status === 'fulfilled' && gold.value.success ? '当前库内暂无已注册黄金因子。' : '黄金因子读取失败。')
    }
    const goldNote = document.createElement('p')
    goldNote.className = 'qr-description'
    goldNote.textContent = '黄金研究需要独立的数据和验证口径。'
    goldSection.append(goldNote)
    this.builtIn.replaceChildren(fundsSection, goldSection)

    if (personal.status === 'fulfilled' && personal.value.length) {
      this.personal.replaceChildren(this.list(personal.value.map(factor => ({
        name: `${factor.label} · v${factor.version}`,
        detail: factor.formula,
        button: '载入此版本',
        action: () => this.openSaved(factor),
      }))))
    } else {
      this.personal.textContent = personal.status === 'fulfilled'
        ? '还没有个人因子。保存日线公式后，版本会出现在这里。'
        : '个人因子读取失败，重新打开因子库可重试。'
    }
  }

  private list(items: { name: string; detail: string; button?: string; action?: () => void }[]): HTMLElement {
    const list = document.createElement('ul')
    list.className = 'qr-factor-list'
    for (const item of items) {
      const row = document.createElement('li')
      const text = document.createElement('div')
      const name = document.createElement('strong')
      const detail = document.createElement('small')
      name.textContent = item.name
      detail.textContent = item.detail
      text.append(name, detail)
      row.append(text)
      if (item.action && item.button) {
        const button = document.createElement('button')
        button.type = 'button'
        button.className = 'btn btn-sm btn-outline'
        button.textContent = item.button
        button.setAttribute('aria-label', `${item.button} · ${item.name}`)
        button.addEventListener('click', item.action)
        row.append(button)
      }
      list.append(row)
    }
    return list
  }
}
