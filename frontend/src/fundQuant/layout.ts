/**
 * Panel 基类 + LayoutManager
 *
 * 每个面板继承 PanelBase，实现 mount() 和 refresh() 方法。
 * LayoutManager 将面板注册到 CSS Grid 并管理可见性。
 */

import { state } from './state'

export interface PanelConfig {
  id: string
  title: string
  defaultGridPos: { x: number; y: number; w: number; h: number }
}

export abstract class PanelBase {
  readonly id: string
  protected title: string
  el: HTMLElement | null = null
  gridPos: { x: number; y: number; w: number; h: number }

  constructor(config: PanelConfig) {
    this.id = config.id
    this.title = config.title
    this.gridPos = config.defaultGridPos
  }

  /** 创建 DOM 结构 */
  abstract render(): HTMLElement

  /** 挂载到容器 */
  mount(container: HTMLElement): void {
    this.el = this.render()
    container.appendChild(this.el)
    this.afterMount()
  }

  /** 挂载后的钩子（绑定事件、初始化数据） */
  protected afterMount(): void { /* override */ }

  /** Tab 激活时调用（子类可覆盖，用于 ECharts resize 等） */
  onActivated(): void { /* override */ }

  onDeactivated(): void { /* override */ }

  /** 刷新面板数据 */
  abstract refresh(): Promise<void>

  /** 面板标题 */
  getTitle(): string { return this.title }
  setTitle(t: string): void { this.title = t }

  /** 销毁清理 */
  destroy(): void {
    this.el?.remove()
    this.el = null
  }
}

export type DashboardView = 'strategies' | 'analysis' | 'funds'

export class LayoutManager {
  private active: PanelBase[] = []
  private readonly groups = new Map<DashboardView, PanelBase[]>()

  constructor(private readonly grid: HTMLElement) {}

  register(view: DashboardView, ...panels: PanelBase[]) {
    this.groups.set(view, panels)
  }

  activate(view: DashboardView) {
    this.deactivate()
    this.grid.dataset.view = view
    this.active = this.groups.get(view)!.filter(panel => {
      if (view === 'analysis' && !state.get('fundPool').length && !['kpi', 'fund_ranking'].includes(panel.id)) return false
      return state.get('layout').panels[panel.id]?.visible !== false
    })
    for (const panel of this.active) {
      if (!panel.el) panel.mount(this.grid)
      panel.el!.hidden = false
      panel.onActivated()
    }
  }

  async refreshAll() {
    await Promise.allSettled(this.active.map(panel => panel.refresh()))
  }

  deactivate() {
    for (const panel of this.active) {
      panel.onDeactivated()
      panel.el!.hidden = true
    }
    this.active = []
  }

  destroy() {
    this.deactivate()
    this.groups.forEach(group => group.forEach(panel => panel.destroy()))
    this.groups.clear()
  }
}
