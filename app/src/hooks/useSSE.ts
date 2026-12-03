import { useEffect, useRef, useState } from 'react'

/**
 * Subscribes to a server-sent-events endpoint (GET, query-string auth).
 * Reconnects if the browser gives up and when the app returns to the foreground
 * (iOS suspends installed PWAs in the background).
 */
export function useSSE(
  url: string | null,
  events: readonly string[],
  onEvent: (name: string, data: Record<string, unknown>) => void,
  onReconnect?: () => void,
): { connected: boolean } {
  const [connected, setConnected] = useState(false)
  const handler = useRef(onEvent)
  const reconnect = useRef(onReconnect)
  useEffect(() => {
    handler.current = onEvent
    reconnect.current = onReconnect
  })
  const eventsKey = events.join(',')

  useEffect(() => {
    if (!url) return
    let es: EventSource | null = null
    let timer: number | undefined
    let disposed = false

    const open = () => {
      es?.close()
      es = new EventSource(url)
      es.onopen = () => setConnected(true)
      es.onerror = () => {
        setConnected(false)
        if (es?.readyState === EventSource.CLOSED && !disposed) {
          window.clearTimeout(timer)
          timer = window.setTimeout(open, 5000)
        }
      }
      for (const name of eventsKey.split(',')) {
        es.addEventListener(name, (e) => {
          let data: Record<string, unknown> = {}
          try {
            const parsed: unknown = JSON.parse((e as MessageEvent<string>).data)
            if (parsed && typeof parsed === 'object') data = parsed as Record<string, unknown>
          } catch {
            /* non-json payload */
          }
          handler.current(name, data)
        })
      }
    }
    open()

    const onVisible = () => {
      if (document.visibilityState === 'visible') {
        open()
        reconnect.current?.()
      }
    }
    document.addEventListener('visibilitychange', onVisible)
    return () => {
      disposed = true
      window.clearTimeout(timer)
      document.removeEventListener('visibilitychange', onVisible)
      es?.close()
      setConnected(false)
    }
  }, [url, eventsKey])

  return { connected }
}
