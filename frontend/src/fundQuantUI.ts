/**
 * fundQuantUI.ts — 重构版
 *
 * 薄委托层，将控制权交给 FundQuantDashboard。
 */

import { FundQuantDashboard } from './fundQuant'
import type { ResearchContext } from './quantResearch/context'

export class FundQuantUI {
  private dashboard: FundQuantDashboard | null = null

  init(container: HTMLDivElement, openResearch: (context: ResearchContext) => void) {
    this.dashboard = new FundQuantDashboard(openResearch)
    this.dashboard.init(container)
  }

  /** 由 main.ts 在 tab 切换时调用 */
  onActivated(): void {
    this.dashboard?.onActivated()
  }

  /** 由 main.ts 在 tab 切离时调用 */
  onDeactivated(): void {
    this.dashboard?.onDeactivated()
  }

  destroy() {
    this.dashboard?.destroy()
    this.dashboard = null
  }
}
