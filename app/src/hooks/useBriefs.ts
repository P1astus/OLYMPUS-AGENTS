import { useCallback, useEffect, useRef, useState } from 'react'
import { api, type Brief } from '../api'
import { useHubEvents } from '../context/Hub'

/**
 * Newest-first briefs, optionally for one agent. Refreshes when the hub announces a new brief
 * and when the app returns to the foreground. `markRead` marks the unread ones as read once shown.
 */
export function useBriefs(agent: string | undefined, limit: number, opts: { markRead?: boolean } = {}) {
  const [briefs, setBriefs] = useState<Brief[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const marked = useRef(new Set<number>())
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  const load = useCallback(async () => {
    try {
      const rows = await api.briefs({ agent, limit })
      if (!alive.current) return
      setBriefs(Array.isArray(rows) ? rows : [])
      setError(null)
    } catch (e) {
      if (alive.current && (e as { status?: number }).status !== 401) setError((e as Error).message)
    }
  }, [agent, limit])

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load()
  }, [load])

  useHubEvents((name, data) => {
    if (name === 'resync') void load()
    if (name === 'brief' && (!agent || data.agent === agent)) void load()
  })

  const { markRead } = opts
  useEffect(() => {
    if (!markRead || !briefs) return
    for (const b of briefs) {
      if (b.read_at || marked.current.has(b.id)) continue
      marked.current.add(b.id)
      api.markBriefRead(b.id).catch(() => marked.current.delete(b.id))
    }
  }, [briefs, markRead])

  return { briefs, error, reload: load }
}
