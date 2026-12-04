export type FactorChoice = { id: string; label: string; version: number }
type Side = 'buy' | 'sell'
type Clause = { factor_id: string; version: number; op: string; threshold: number }
type Group = { match: string; tests: Clause[] }
export type Conditions = Record<Side, Group>

export const conditionEditorMarkup = `
  <fieldset class="qr-strategy-conditions" data-conditions hidden>
    <legend>因子买卖条件</legend>
    <div data-side="buy">
      <label>买入条件<select data-match><option value="all">全部成立</option><option value="any">任一成立</option></select></label>
      <div data-clauses></div><button type="button" class="btn btn-outline" data-add="buy">添加买入条件</button>
    </div>
    <div data-side="sell">
      <label>卖出条件<select data-match><option value="all">全部成立</option><option value="any">任一成立</option></select></label>
      <div data-clauses></div><button type="button" class="btn btn-outline" data-add="sell">添加卖出条件</button>
    </div>
  </fieldset>`

export class ConditionEditor {
  private factors: FactorChoice[] = []

  constructor(private readonly element: HTMLElement, private readonly edit: () => void) {
    for (const side of ['buy', 'sell'] as const) {
      this.side(side).querySelector<HTMLButtonElement>('[data-add]')!.onclick = () => {
        this.add(side)
        this.edit()
      }
    }
  }

  configure(enabled: boolean, factors: FactorChoice[], rules?: Conditions): void {
    this.element.hidden = !enabled
    this.factors = factors
    for (const side of ['buy', 'sell'] as const) {
      const element = this.side(side)
      element.querySelector<HTMLElement>('[data-clauses]')!.replaceChildren()
      element.querySelector<HTMLSelectElement>('[data-match]')!.value = rules?.[side].match ?? 'all'
      if (enabled) {
        const tests = rules?.[side].tests
        if (tests) tests.forEach(test => this.add(side, test))
        else if (side === 'buy') this.add(side)
      }
    }
  }

  private side(side: Side): HTMLElement {
    return this.element.querySelector<HTMLElement>('[data-side="' + side + '"]')!
  }

  private add(side: Side, test?: Clause): void {
    const parent = this.side(side).querySelector<HTMLElement>('[data-clauses]')!
    if (parent.children.length >= 8) return
    const row = document.createElement('div')
    row.className = 'qr-condition-row'
    row.innerHTML = `
      <select data-factor aria-label="因子和版本"></select>
      <select data-op aria-label="比较方式">
        <option value="&gt;">&gt;</option><option value="&gt;=">&gt;=</option>
        <option value="&lt;">&lt;</option><option value="&lt;=">&lt;=</option>
      </select>
      <input data-value type="number" step="any" aria-label="条件阈值">
      <button type="button" class="btn btn-outline" data-remove>移除</button>`
    const factor = row.querySelector<HTMLSelectElement>('[data-factor]')!
    factor.append(new Option('选择因子', ''), ...this.factors.map(item => new Option(
      item.version ? item.label + ' · v' + item.version : item.label,
      item.id + '/' + item.version,
    )))
    factor.value = test ? test.factor_id + '/' + test.version : ''
    row.querySelector<HTMLSelectElement>('[data-op]')!.value = test?.op ?? (side === 'buy' ? '>' : '<')
    row.querySelector<HTMLInputElement>('[data-value]')!.value = String(test?.threshold ?? 0)
    row.querySelector<HTMLButtonElement>('[data-remove]')!.onclick = () => { row.remove(); this.edit() }
    parent.append(row)
  }

  read(): Conditions {
    const group = (side: Side): Group => ({
      match: this.side(side).querySelector<HTMLSelectElement>('[data-match]')!.value,
      tests: Array.from(this.side(side).querySelector<HTMLElement>('[data-clauses]')!.children).map(node => {
        const value = node.querySelector<HTMLSelectElement>('[data-factor]')!.value
        const threshold = node.querySelector<HTMLInputElement>('[data-value]')!.valueAsNumber
        if (!value || !Number.isFinite(threshold)) throw new Error('请选择条件因子并填写阈值')
        const [factor_id, version] = value.split('/')
        return { factor_id, version: Number(version), op: node.querySelector<HTMLSelectElement>('[data-op]')!.value, threshold }
      }),
    })
    return { buy: group('buy'), sell: group('sell') }
  }
}
