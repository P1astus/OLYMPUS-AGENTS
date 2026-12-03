import type { Counter } from '../api'

const PLURAL: Record<string, string> = { comment: 'comments', connect: 'connection requests', post: 'posts' }
const CARD: Record<string, string> = { comment: 'Comments today', connect: 'Invites today', post: 'Posts today' }

export const counterLabel = (kind: string) => CARD[kind] ?? `${kind}s today`

/** "Today: 4 of 6 comments, 3 of 5 connection requests." Built only from the hub's counters. */
export function counterSentence(counters: Record<string, Counter> | undefined): string {
  const parts = Object.entries(counters ?? {}).map(
    ([k, c]) => `${c.today.toLocaleString()}${c.cap_today != null ? ` of ${c.cap_today.toLocaleString()}` : ''} ${PLURAL[k] ?? `${k}s`}`,
  )
  return parts.length ? `Today: ${parts.join(', ')}.` : 'Nothing logged today.'
}
