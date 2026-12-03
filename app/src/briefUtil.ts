import type { CanvasToken } from './api'
import { safeUrl, str } from './util'

/* Formatting helpers shared by the per-agent Brief views. */

/** "+0.98%", "−1.20%" (true minus), "—" when missing. Never colour alone. */
export function fmtPct(v: number | null | undefined): string {
  if (typeof v !== 'number' || !Number.isFinite(v)) return '—'
  const abs = Math.abs(v).toLocaleString('en-GB', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  return `${v > 0 ? '+' : v < 0 ? '−' : ''}${abs}%`
}
export function pctTone(v: number | null | undefined): 'up' | 'down' | 'flat' {
  if (typeof v !== 'number' || !Number.isFinite(v) || Math.abs(v) < 0.005) return 'flat'
  return v > 0 ? 'up' : 'down'
}

/** "12,345.67", "€1,234.50", "1,029.00 PLN"; "—" when missing. */
export function fmtMoney(v: number | null | undefined, currency?: string | null): string {
  if (typeof v !== 'number' || !Number.isFinite(v)) return '—'
  const n = v.toLocaleString('en-GB', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
  if (!currency) return n
  if (currency === 'EUR') return `€${n}`
  if (currency === 'USD') return `$${n}`
  if (currency === 'GBP') return `£${n}`
  return `${n} ${currency}`
}
export const eur = (v: number | null | undefined) => fmtMoney(v, 'EUR')

/** Hostname without "www.", for source links. */
export function domain(u: unknown): string {
  const url = safeUrl(u)
  if (!url) return ''
  try {
    return new URL(url).hostname.replace(/^www\./, '')
  } catch {
    return ''
  }
}

/** Canvas appends "(2026-2027-200-DEMO1004)" to course names; drop it. */
export function cleanCourse(s: unknown): string {
  return str(s)
    .replace(/\s*\(\d{4}-\d{4}[^)]*\)/g, '')
    .trim()
}

/** Local calendar-day difference between a date and now (0 = today). */
export function dayDiff(d: Date, now = new Date()): number {
  const a = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()
  const b = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()
  return Math.round((a - b) / 86400000)
}

export function timeOf(d: Date): string {
  return d.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit', hour12: false })
}

/** "Today", "Tomorrow", "Fri 4 Dec". */
export function dayLabel(d: Date, now = new Date()): string {
  const diff = dayDiff(d, now)
  if (diff === 0) return 'Today'
  if (diff === 1) return 'Tomorrow'
  return d.toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short' })
}

/** "today 23:59", "tomorrow 09:00", "in 3 days", "2 days overdue". */
export function relDue(d: Date, now = new Date()): string {
  const diff = dayDiff(d, now)
  const t = timeOf(d)
  if (d.getTime() < now.getTime()) return diff === 0 ? `today ${t} (passed)` : `${-diff} day${diff === -1 ? '' : 's'} overdue`
  if (diff === 0) return `today ${t}`
  if (diff === 1) return `tomorrow ${t}`
  return `in ${diff} days`
}

export function asArray<T>(v: unknown): T[] {
  return Array.isArray(v) ? (v as T[]) : []
}
export function isRecord(v: unknown): v is Record<string, unknown> {
  return !!v && typeof v === 'object' && !Array.isArray(v)
}

/** An array of objects; anything else (null, strings, nested arrays) is dropped. */
export function records<T>(v: unknown): T[] {
  return (Array.isArray(v) ? v.filter(isRecord) : []) as T[]
}

export function canvasUserName(t: CanvasToken | null): string {
  const u = t?.canvas_user
  if (typeof u === 'string') return u
  if (u && typeof u === 'object') return u.short_name || u.name || ''
  return ''
}

/** "Expires 30 Dec · 30 days left" / "Expired". */
export function tokenStatus(t: CanvasToken): string {
  if (!t.set) return 'No token saved.'
  if (t.expired) return 'Expired.'
  const d = t.expires_on ? new Date(`${t.expires_on}T12:00:00`) : null
  const date = d && !Number.isNaN(d.getTime()) ? d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' }) : ''
  const left = typeof t.days_left === 'number' ? `${t.days_left} day${t.days_left === 1 ? '' : 's'} left` : ''
  return [date && `Expires ${date}`, left].filter(Boolean).join(' · ') || 'Connected.'
}
