/* Small formatting helpers for Odysseus research runs. */
export const modeName = (m: unknown) => (m === 'deep' ? 'Deep research' : m === 'normal' ? 'Normal research' : 'Research')

/** Elapsed as m:ss, or h:mm:ss past an hour. */
export function clock(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000))
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  const ss = String(s % 60).padStart(2, '0')
  return h ? `${h}:${String(m).padStart(2, '0')}:${ss}` : `${m}:${ss}`
}

/** "12 min" for the agent header. */
export function minutesText(ms: number): string {
  const m = Math.floor(Math.max(0, ms) / 60000)
  return m < 1 ? 'just started' : m < 60 ? `${m} min` : `${Math.floor(m / 60)} h ${m % 60} min`
}

