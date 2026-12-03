import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { api, eventsUrl, type Agent, type Approval, type OdysseusMode, type OdysseusRunStats } from '../api'
import { isRecord } from '../briefUtil'
import { str } from '../util'
import { useSSE } from '../hooks/useSSE'

export type HubEventName = 'action' | 'approval' | 'run' | 'alert' | 'brief' | 'resync'
export type HubListener = (name: HubEventName, data: Record<string, unknown>) => void

export interface HubAlert {
  id: number
  title: string
  message: string
}
/** The Odysseus research run in progress, from /api/agents and SSE `run` events. */
export interface OdysseusLive {
  run_id: number | string | null
  mode: OdysseusMode
  started_at: string | null
  step: string
  stats?: OdysseusRunStats
}
export interface Toast {
  id: number
  text: string
  kind: 'ok' | 'error'
}

interface HubCtx {
  agents: Agent[] | null
  agentsError: string | null
  reloadAgents: () => Promise<void>
  pendingCount: number
  /** Pending approvals across all agents (each has `agent` = backend id). */
  pending: Approval[]
  /** Backend ids of agents with an action running right now. */
  running: ReadonlySet<string>
  /** Odysseus research run in progress, or null. */
  odysseusRun: OdysseusLive | null
  setOdysseusRun: (r: OdysseusLive | null) => void
  /** True when the hub runs in dry-run mode (nothing is sent to LinkedIn). Null until known. */
  dryRun: boolean | null
  reloadPending: () => Promise<void>
  alerts: HubAlert[]
  dismissAlert: (id: number) => void
  toasts: Toast[]
  toast: (text: string, kind?: Toast['kind']) => void
  subscribe: (fn: HubListener) => () => void
  live: boolean
}

const Ctx = createContext<HubCtx | null>(null)
const EVENTS = ['action', 'approval', 'run', 'alert', 'brief'] as const

let seq = 1

const modeOf = (v: unknown, fallback: OdysseusMode = 'normal'): OdysseusMode => (v === 'deep' ? 'deep' : v === 'normal' ? 'normal' : fallback)

function toAlert(d: Record<string, unknown>): HubAlert {
  const pick = (...keys: string[]) => {
    for (const k of keys) if (typeof d[k] === 'string' && d[k]) return d[k] as string
    return ''
  }
  const message = pick('message', 'body', 'reason', 'text') || JSON.stringify(d)
  const agent = pick('agent')
  const title = pick('title') || (agent ? `${agent} needs attention` : 'Alert')
  return { id: seq++, title, message }
}

export function HubProvider({ children }: { children: ReactNode }) {
  const [agents, setAgents] = useState<Agent[] | null>(null)
  const [agentsError, setAgentsError] = useState<string | null>(null)
  const [pending, setPendingList] = useState<Approval[]>([])
  const [running, setRunning] = useState<ReadonlySet<string>>(new Set())
  const [odyRun, setOdyRun] = useState<OdysseusLive | null>(null)
  const [dryRun, setDryRun] = useState<boolean | null>(null)
  const [alerts, setAlerts] = useState<HubAlert[]>([])
  const [toasts, setToasts] = useState<Toast[]>([])
  const listeners = useRef(new Set<HubListener>())

  const reloadAgents = useCallback(async () => {
    try {
      const list = await api.agents()
      setAgents(list)
      setAgentsError(null)
      const od = list.find((a) => a.name === 'odysseus')
      if (od) {
        const r = isRecord(od.status?.running) ? od.status.running : null
        setOdyRun((cur) =>
          r
            ? {
                run_id: (r.run_id as number | string | undefined) ?? cur?.run_id ?? null,
                mode: modeOf(r.mode, cur?.mode),
                started_at: str(r.started_at) || cur?.started_at || null,
                step: str(r.current_step) || cur?.step || '',
                stats: cur?.stats,
              }
            : null,
        )
      }
    } catch (e) {
      if ((e as { status?: number }).status !== 401) setAgentsError((e as Error).message)
    }
  }, [])
  const reloadPending = useCallback(async () => {
    try {
      setPendingList(await api.approvals('pending'))
    } catch {
      /* badge is best-effort */
    }
  }, [])
  // Agents with an action in status 'running' in recent activity; SSE 'run' events keep it live between fetches.
  const reloadRunning = useCallback(async () => {
    try {
      const recent = await api.activity({ limit: 20 })
      setRunning(new Set(recent.filter((a) => a.status === 'running').map((a) => a.agent)))
    } catch {
      /* best-effort */
    }
  }, [])

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void reloadAgents()
    void reloadPending()
    void reloadRunning()
    api.health().then((h) => setDryRun(h.dry_run ?? null), () => undefined)
  }, [reloadAgents, reloadPending, reloadRunning])

  const subscribe = useCallback((fn: HubListener) => {
    listeners.current.add(fn)
    return () => {
      listeners.current.delete(fn)
    }
  }, [])

  const toast = useCallback((text: string, kind: Toast['kind'] = 'ok') => {
    const id = seq++
    setToasts((t) => [...t, { id, text, kind }])
    window.setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), kind === 'error' ? 6000 : 3000)
  }, [])

  const debounce = useRef<number | undefined>(undefined)
  const { connected } = useSSE(
    eventsUrl(),
    EVENTS,
    (name, data) => {
      const ev = name as HubEventName
      if (ev === 'alert') setAlerts((a) => [...a.slice(-2), toAlert(data)])
      if (ev === 'approval') void reloadPending()
      if (ev === 'run' && typeof data.agent === 'string') {
        const id = data.agent
        setRunning((cur) => {
          const next = new Set(cur)
          if (data.state === 'start' || data.state === 'started' || data.state === 'progress') next.add(id)
          else next.delete(id)
          return next
        })
      }
      if (ev === 'run' && data.agent === 'odysseus') {
        const state = str(data.state)
        // Any ending state (finished, finish, done, paused, yielded, failed) closes the live panel.
        if (state !== 'start' && state !== 'started' && state !== 'progress') setOdyRun(null)
        else
          setOdyRun((cur) => ({
            run_id: (data.run_id as number | string | undefined) ?? cur?.run_id ?? null,
            mode: modeOf(data.mode, cur?.mode),
            started_at: str(data.started_at) || cur?.started_at || new Date().toISOString(),
            step: str(data.step) || cur?.step || '',
            stats: isRecord(data.stats) ? (data.stats as OdysseusRunStats) : cur?.stats,
          }))
      }
      if (ev === 'action') void reloadRunning()
      if (ev === 'action' || ev === 'run' || ev === 'alert') {
        window.clearTimeout(debounce.current)
        debounce.current = window.setTimeout(() => void reloadAgents(), 400)
      }
      listeners.current.forEach((fn) => fn(ev, data))
    },
    () => {
      void reloadAgents()
      void reloadPending()
      void reloadRunning()
      listeners.current.forEach((fn) => fn('resync', {}))
    },
  )

  const runningAll = useMemo<ReadonlySet<string>>(() => (odyRun ? new Set([...running, 'odysseus']) : running), [running, odyRun])

  const value = useMemo<HubCtx>(
    () => ({
      agents,
      agentsError,
      reloadAgents,
      pendingCount: pending.length,
      pending,
      running: runningAll,
      odysseusRun: odyRun,
      setOdysseusRun: setOdyRun,
      dryRun,
      reloadPending,
      alerts,
      dismissAlert: (id) => setAlerts((a) => a.filter((x) => x.id !== id)),
      toasts,
      toast,
      subscribe,
      live: connected,
    }),
    [agents, agentsError, reloadAgents, pending, runningAll, odyRun, dryRun, reloadPending, alerts, toasts, toast, subscribe, connected],
  )
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>
}

export function useHub(): HubCtx {
  const c = useContext(Ctx)
  if (!c) throw new Error('useHub outside HubProvider')
  return c
}

/** Run a callback on hub events (latest closure is always used). */
export function useHubEvents(fn: HubListener): void {
  const { subscribe } = useHub()
  const ref = useRef(fn)
  useEffect(() => {
    ref.current = fn
  })
  useEffect(() => subscribe((n, d) => ref.current(n, d)), [subscribe])
}
