import { useCallback, useEffect, useState } from 'react'
import { api, type OdysseusBuild } from '../api'
import { isRecord } from '../briefUtil'
import { useHubEvents } from '../context/Hub'
import { str, timeAgo } from '../util'
import { ErrorNote } from './Bits'
import '../odysseus.css'

/* "Builds": changes Odysseus made to itself or Olympus, and what happened to each. */

const STATUS: Record<string, { label: string; cls: string }> = {
  building: { label: 'Building', cls: 'tag' },
  waiting_for_you: { label: 'Waiting for you', cls: 'tag tag-ok' },
  merged: { label: 'Merged', cls: 'tag' },
  rejected: { label: 'Rejected', cls: 'tag' },
  failed: { label: 'Failed', cls: 'tag tag-bad' },
}

export function OdysseusBuilds() {
  const [builds, setBuilds] = useState<OdysseusBuild[] | null>(null)
  const [err, setErr] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const r = await api.odysseusBuilds(10)
      setBuilds(Array.isArray(r) ? r.filter((b) => isRecord(b)) : [])
      setErr(null)
    } catch (e) {
      if ((e as { status?: number }).status !== 401) setErr((e as Error).message)
    }
  }, [])
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load()
  }, [load])
  useHubEvents((name) => {
    if (name === 'approval' || name === 'resync') void load()
  })

  if (!builds && !err) return null
  if (builds && builds.length === 0 && !err) return null

  return (
    <details className="od-runs od-builds">
      <summary>
        <span>Builds</span>
        {builds && <span className="sec-meta num">{builds.length}</span>}
      </summary>
      {err && <ErrorNote message={err} onRetry={() => void load()} />}
      <ul>
        {builds?.map((b, i) => {
          const st = STATUS[str(b.status)] ?? { label: str(b.status) || 'Unknown', cls: 'tag' }
          const when = b.finished_at ?? b.started_at
          const reason = str(b.reason)
          return (
            <li key={`${b.build_id}:${i}`}>
              <span className="od-runs-top">
                <b className="od-build-t">{str(b.title) || 'Untitled change'}</b>
                <span className={st.cls}>{st.label}</span>
              </span>
              {when && <span className="od-mute od-runs-note">{timeAgo(when)}</span>}
              {b.status === 'failed' && reason && <span className="od-mute od-runs-note">{reason}</span>}
            </li>
          )
        })}
      </ul>
    </details>
  )
}
