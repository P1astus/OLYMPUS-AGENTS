import type { Approval, OpportunityOutcome } from './api'
import { isRecord } from './briefUtil'
import { str } from './util'

export const finite = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) ? v : null)

/** "€1,234", "−€12", "€123M" when huge. Missing becomes "—". */
export function euros(v: unknown, opts: { compactFrom?: number } = {}): string {
  const n = finite(v)
  if (n === null) return '—'
  const abs = Math.abs(n)
  const sign = n < 0 ? '−' : ''
  if (abs >= (opts.compactFrom ?? 1e7)) {
    return `${sign}€${abs.toLocaleString('en-GB', { notation: 'compact', maximumFractionDigits: 1 })}`
  }
  return `${sign}€${Math.round(abs).toLocaleString('en-GB')}`
}

export const OUTCOMES: Array<{ id: OpportunityOutcome; label: string }> = [
  { id: 'replied', label: 'Replied' },
  { id: 'interested', label: 'Interested' },
  { id: 'proposal_sent', label: 'Proposal sent' },
  { id: 'verbal_yes', label: 'Verbal yes' },
  { id: 'paid', label: 'Paid' },
  { id: 'no_reply', label: 'No reply' },
  { id: 'declined', label: 'Declined' },
]
export const outcomeLabel = (id: string) => OUTCOMES.find((o) => o.id === id)?.label ?? id.replace(/_/g, ' ')

export function plainValue(v: unknown): string {
  if (typeof v === 'string') return v
  if (typeof v === 'number' && Number.isFinite(v)) return String(v)
  if (typeof v === 'boolean') return v ? 'Yes' : 'No'
  if (Array.isArray(v)) return v.map(plainValue).filter(Boolean).join(', ')
  if (isRecord(v)) {
    return Object.entries(v)
      .map(([k, x]) => {
        const t = plainValue(x)
        return t ? `${label(k)}: ${t}` : ''
      })
      .filter(Boolean)
      .join(' · ')
  }
  return ''
}

export function label(key: string): string {
  const t = key.replace(/_/g, ' ').trim()
  return t.charAt(0).toUpperCase() + t.slice(1)
}

export type Row = { key: string; label: string; text: string }

/** Readable rows from a payload: text, numbers and flat lists. Ids and empty values are skipped, no JSON is shown. */
export function fieldRows(payload: Record<string, unknown>, skip: string[] = []): Row[] {
  const out: Row[] = []
  for (const [key, v] of Object.entries(payload)) {
    if (skip.includes(key) || key === 'id' || key.endsWith('_id') || key.endsWith('_ids')) continue
    const text = plainValue(v).trim()
    if (text) out.push({ key, label: label(key), text })
  }
  return out
}

/** Summary text for the history list: no JSON, no LinkedIn assumptions. */
export function approvalSummary(a: Approval): string {
  if (a.kind === 'opportunity') {
    const biz = isRecord(a.payload.business) ? a.payload.business : {}
    const place = [str(biz.city), str(biz.country)].filter(Boolean).join(', ')
    return [str(biz.name), place].filter(Boolean).join(' · ') || a.title
  }
  return fieldRows(a.payload, ['title'])
    .map((r) => r.text)
    .join('\n\n')
}

