import { PanelBase } from '../layout'
import { fundQuantApi } from '../api'

/** 只展示基金模拟账本本身的值；基金池信号不能证明已有投资收益。 */
export class KPIBar extends PanelBase {
  constructor() {
    super({ id: 'kpi', title: '基金模拟组合', defaultGridPos: { x: 0, y: 0, w: 3, h: 0 } })
  }

  render(): HTMLElement {
    const el = document.createElement('section')
    el.className = 'fq-ledger'
    return el
  }

  async refresh() {
    const el = this.el
    if (!el) return
    el.textContent = '正在读取基金模拟组合…'
    try {
      const { success, data } = await fundQuantApi.getPortfolioKPI()
      if (!success || !data) throw new Error()
      const count = Object.keys(data.positions).length
      if (!count && !data.history_count) {
        el.textContent = '基金模拟组合暂无持仓或交易记录。场内组合请在投资总览中查看。'
        return
      }
      el.innerHTML = '<h3>基金模拟组合</h3><dl class="fq-kpis"></dl>'
      for (const [name, value] of [
        ['模拟资产（元）', data.total_value], ['现金（元）', data.cash],
        ['累计收益（%）', data.return_pct], ['持仓数量', count],
      ] as const) {
        const cell = document.createElement('div')
        const title = document.createElement('dt')
        const amount = document.createElement('dd')
        title.textContent = name
        amount.textContent = Number.isFinite(value) ? value.toLocaleString('zh-CN', { maximumFractionDigits: 2 }) : '—'
        cell.append(title, amount)
        el.querySelector('dl')!.append(cell)
      }
    } catch {
      el.textContent = '基金模拟组合读取失败，请稍后重试。'
    }
  }
}
