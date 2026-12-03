/** Backend datetimes are UTC; SQLite may drop the offset, so assume UTC when missing. */
export function parseDate(iso: string): Date {
  const hasTz = /([zZ]|[+-]\d{2}:?\d{2})$/.test(iso)
  return new Date(hasTz ? iso : `${iso}Z`)
}

export function timeAgo(iso: string | null | undefined, now = Date.now()): string {
  if (!iso) return ''
  const s = Math.round((now - parseDate(iso).getTime()) / 1000)
  if (s < 0) return inTime(-s)
  if (s < 45) return 'just now'
  if (s < 3600) return `${Math.max(1, Math.round(s / 60))}m ago`
  if (s < 86400) return `${Math.round(s / 3600)}h ago`
  if (s < 7 * 86400) return `${Math.round(s / 86400)}d ago`
  return parseDate(iso).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
}

function inTime(s: number): string {
  if (s < 90) return 'in a moment'
  if (s < 3600) return `in ${Math.round(s / 60)}m`
  if (s < 86400) return `in ${Math.round(s / 3600)}h`
  return `in ${Math.round(s / 86400)}d`
}

export function formatRun(iso: string): { when: string; rel: string } {
  const d = parseDate(iso)
  const today = new Date()
  const sameDay = d.toDateString() === today.toDateString()
  const tomorrow = new Date(today.getTime() + 86400000).toDateString() === d.toDateString()
  const time = d.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit', hour12: false })
  const when = sameDay ? `Today ${time}` : tomorrow ? `Tomorrow ${time}` : `${d.toLocaleDateString(undefined, { weekday: 'short' })} ${time}`
  return { when, rel: timeAgo(iso) }
}

export function truncate(s: string, n: number): string {
  const t = s.replace(/\s+/g, ' ').trim()
  return t.length > n ? `${t.slice(0, n - 1)}…` : t
}

/** Only allow http(s) links from untrusted data. */
export function safeUrl(u: unknown): string | null {
  if (typeof u !== 'string') return null
  try {
    const url = new URL(u)
    return url.protocol === 'https:' || url.protocol === 'http:' ? url.href : null
  } catch {
    return null
  }
}

export function str(v: unknown): string {
  return typeof v === 'string' ? v : ''
}

export function cx(...parts: Array<string | false | null | undefined>): string {
  return parts.filter(Boolean).join(' ')
}

/** "56k", "1.2M" — compact token counts. */
export function compactNumber(n: number): string {
  if (n >= 1_000_000) return `${+(n / 1_000_000).toFixed(1)}M`
  if (n >= 1000) return `${Math.round(n / 1000)}k`
  return String(n)
}

/** Reset time from Unix seconds: "Resets in 2h 14m" within a day, otherwise "Resets Tue 14:00" (local). */
export function formatReset(unixSeconds: number, now = Date.now()): string {
  const ms = unixSeconds * 1000 - now
  if (ms <= 0) return 'Resets any moment'
  if (ms < 86400000) {
    const mins = Math.max(1, Math.round(ms / 60000))
    const h = Math.floor(mins / 60)
    const m = mins % 60
    return `Resets in ${h > 0 ? `${h}h ` : ''}${m}m`.replace(' 0m', '')
  }
  const d = new Date(unixSeconds * 1000)
  const day = d.toLocaleDateString(undefined, { weekday: 'short' })
  const time = d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', hour12: false })
  return `Resets ${day} ${time}`
}

/** "17:07" in the viewer's 24-hour local time. */
export function hhmm(iso: string): string {
  return parseDate(iso).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit', hour12: false })
}

/** Soonest upcoming run of an agent, if the hub reports any. */
export function nextRunAt(agent: { next_runs?: string[]; next_runs_detail?: Array<{ at: string }> }): string | null {
  const all = agent.next_runs_detail?.length ? agent.next_runs_detail.map((r) => r.at) : (agent.next_runs ?? [])
  const sorted = [...all].sort((a, b) => parseDate(a).getTime() - parseDate(b).getTime())
  return sorted[0] ?? null
}
