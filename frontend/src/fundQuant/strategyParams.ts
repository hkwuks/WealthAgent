import { state } from './state'

const storageKey = (strategy: string) => 'fundQuant.strategyParams.' + strategy
const configured = new Map<string, Record<string, unknown>>()

export function strategyParams(strategy: string): Record<string, unknown> {
  let params = configured.get(strategy)
  if (!params) {
    try { params = JSON.parse(localStorage.getItem(storageKey(strategy)) || '{}') } catch { /* 存储不可用 */ }
  }
  if (strategy === 'all_weather_aurora') return { mode: 'fixed', ...params }
  if (strategy === 'black_litterman_aurora') return { ...params, views: state.get('blViews') }
  return { ...params }
}

export function saveStrategyParams(strategy: string, params: Record<string, unknown>): void {
  configured.set(strategy, params)
  try { localStorage.setItem(storageKey(strategy), JSON.stringify(params)) } catch { /* 仅保存在本次会话 */ }
}

export function resetStrategyParams(strategy: string): void {
  configured.set(strategy, {})
  try { localStorage.removeItem(storageKey(strategy)) } catch { /* 已重置本次会话 */ }
}
