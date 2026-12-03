import { useEffect, useState } from 'react'

/** Current time, re-read every `ms` while `on`. Used for elapsed timers. */
export function useNow(ms: number, on: boolean): number {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!on) return
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setNow(Date.now())
    const t = window.setInterval(() => setNow(Date.now()), ms)
    return () => window.clearInterval(t)
  }, [ms, on])
  return now
}
