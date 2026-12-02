export type ResearchContext =
  | { view: 'daily'; code?: string; factor?: string; label?: string }
  | { view: 'nav'; code?: string; factor?: string }

export function fundResearchContext(
  code: string,
  market: string | undefined,
  factor?: string,
  label?: string,
): ResearchContext {
  if (market === 'on_exchange' && /^(51|56|58|15)\d{4}$/.test(code) && (!factor || factor.startsWith('tech_'))) {
    return { view: 'daily', code, factor, label }
  }
  return { view: 'nav', code, factor }
}
