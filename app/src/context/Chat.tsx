import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { api, streamChat, type OffersPayload } from '../api'

export interface ChatMsg {
  id: number
  role: 'user' | 'assistant'
  text: string
  streaming?: boolean
  error?: boolean
  /** The stream dropped but the hub is still working on this reply. */
  pending?: boolean
  /** Kairos result cards; absent for history reloads (the text is the fallback). */
  offers?: OffersPayload
}
interface Thread {
  msgs: ChatMsg[]
  loaded: boolean
  loading: boolean
  loadError: string | null
  sending: boolean
  /** Transient "working" text from the agent; cleared on delta/done/error. */
  status: string | null
}
const EMPTY: Thread = { msgs: [], loaded: false, loading: false, loadError: null, sending: false, status: null }

interface ChatCtx {
  thread: (agent: string) => Thread
  loadHistory: (agent: string) => void
  send: (agent: string, text: string) => void
}
const Ctx = createContext<ChatCtx | null>(null)
let mid = 1

/** Chat state lives above the router so streaming survives tab switches. */
export function ChatProvider({ children }: { children: ReactNode }) {
  const [threads, setThreads] = useState<Record<string, Thread>>({})
  const inflight = useRef(new Set<string>())
  // Kairos remembers a follow-up question per chat session, so each app session gets one id.
  const chatIds = useRef(new Map<string, string>())

  const patch = useCallback((agent: string, fn: (t: Thread) => Thread) => {
    setThreads((all) => ({ ...all, [agent]: fn(all[agent] ?? EMPTY) }))
  }, [])

  const loadHistory = useCallback(
    (agent: string) => {
      if (inflight.current.has(agent)) return
      inflight.current.add(agent)
      patch(agent, (t) => ({ ...t, loading: true, loadError: null }))
      api
        .chatHistory(agent)
        .then((turns) =>
          patch(agent, (t) => ({
            ...t,
            loading: false,
            loaded: true,
            // keep anything sent while the history was loading
            msgs: [...turns.map((x) => ({ id: mid++, role: x.role, text: x.text })), ...t.msgs],
          })),
        )
        .catch((e: Error) => patch(agent, (t) => ({ ...t, loading: false, loadError: e.message })))
        .finally(() => inflight.current.delete(agent))
    },
    [patch],
  )

  // Replies that finished while the app was in the background: poll the saved history
  // (only while the app is visible) and swap it in once the answer to `userText` is there.
  const pending = useRef(new Map<string, { userText: string; since: number }>())
  const timer = useRef<number | undefined>(undefined)

  const checkPending = useCallback(() => {
    if (document.visibilityState !== 'visible') return
    for (const [agent, { userText, since }] of pending.current) {
      if (Date.now() - since > 15 * 60_000) {
        pending.current.delete(agent)
        continue
      }
      api
        .chatHistory(agent)
        .then((turns) => {
          const n = turns.length
          if (n >= 2 && turns[n - 1].role === 'assistant' && turns[n - 2].text === userText) {
            pending.current.delete(agent)
            patch(agent, (t) => ({ ...t, loaded: true, msgs: turns.map((x) => ({ id: mid++, role: x.role, text: x.text })) }))
          }
        })
        .catch(() => {})
    }
    if (pending.current.size === 0 && timer.current !== undefined) {
      window.clearInterval(timer.current)
      timer.current = undefined
    }
  }, [patch])

  const watchPending = useCallback(
    (agent: string, userText: string) => {
      pending.current.set(agent, { userText, since: Date.now() })
      if (timer.current === undefined) timer.current = window.setInterval(checkPending, 10_000)
    },
    [checkPending],
  )

  useEffect(() => {
    document.addEventListener('visibilitychange', checkPending)
    return () => {
      document.removeEventListener('visibilitychange', checkPending)
      if (timer.current !== undefined) window.clearInterval(timer.current)
    }
  }, [checkPending])

  const send = useCallback(
    (agent: string, text: string) => {
      const userMsg: ChatMsg = { id: mid++, role: 'user', text }
      const botId = mid++
      patch(agent, (t) => ({
        ...t,
        sending: true,
        status: null,
        msgs: [...t.msgs, userMsg, { id: botId, role: 'assistant', text: '', streaming: true }],
      }))
      const update = (fn: (m: ChatMsg) => ChatMsg) =>
        patch(agent, (t) => ({ ...t, msgs: t.msgs.map((m) => (m.id === botId ? fn(m) : m)) }))
      let chatId: string | undefined
      if (agent === 'kairos') {
        chatId = chatIds.current.get(agent) ?? crypto.randomUUID()
        chatIds.current.set(agent, chatId)
      }
      void streamChat(agent, text, {
        onOffers: (payload) => update((m) => ({ ...m, offers: payload })),
        onStatus: (s) => patch(agent, (t) => (t.sending ? { ...t, status: s } : t)),
        onDelta: (d) => {
          update((m) => ({ ...m, text: m.text + d }))
          patch(agent, (t) => (t.status ? { ...t, status: null } : t))
        },
        onDone: (full) => {
          update((m) => ({ ...m, text: full || m.text, streaming: false }))
          patch(agent, (t) => ({ ...t, sending: false, status: null }))
        },
        onLost: () => {
          update((m) => ({
            ...m,
            text: 'Still working on this in the background. You’ll get a notification when it’s done.',
            streaming: false,
            pending: true,
          }))
          patch(agent, (t) => ({ ...t, sending: false, status: null }))
          watchPending(agent, text)
        },
        onError: (message) => {
          update((m) => ({ ...m, text: m.text ? `${m.text}\n\n${message}` : message, streaming: false, error: true }))
          patch(agent, (t) => ({ ...t, sending: false, status: null }))
        },
      }, undefined, chatId)
    },
    [patch, watchPending],
  )

  const value = useMemo<ChatCtx>(
    () => ({ thread: (a) => threads[a] ?? EMPTY, loadHistory, send }),
    [threads, loadHistory, send],
  )
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>
}

export function useChat(): ChatCtx {
  const c = useContext(Ctx)
  if (!c) throw new Error('useChat outside ChatProvider')
  return c
}
