import { useCallback, useEffect, useRef, useState } from 'react'
import { api, type OdysseusMode, type OdysseusRun, type OdysseusRunStats } from '../api'
import { useHub, useHubEvents } from '../context/Hub'
import { useNow } from '../hooks/useNow'
import { finite } from '../odysseusUtil'
import { clock, modeName } from '../runUtil'
import { parseDate, str, timeAgo } from '../util'

const when = (iso: string | null | undefined) => (iso ? parseDate(iso).getTime() : NaN)

function minutesOf(r: OdysseusRun): number | null {
  const m = finite(r.stats?.minutes)
  if (m !== null) return Math.max(1, Math.round(m))
  const a = when(r.started_at)
  const b = when(r.finished_at)
  return Number.isNaN(a) || Number.isNaN(b) ? null : Math.max(1, Math.round((b - a) / 60000))
}

const cardsText = (n: number | null) => (n === null ? '' : n === 0 ? 'no cards' : `${n} card${n === 1 ? '' : 's'}`)

function resultText(r: OdysseusRun): string {
  const mins = minutesOf(r)
  const cards = cardsText(finite(r.stats?.cards_created))
  const note = str(r.note)
  if (r.status === 'done') return ['Done' + (mins ? ` in ${mins} min` : ''), cards].filter(Boolean).join(' · ')
  if (r.status === 'paused') return `Paused${note ? `: ${note}` : ''}`
  if (r.status === 'failed') return `Failed${note ? `: ${note}` : ''}`
  return note || 'Finished'
}

const num = (v: unknown) => finite(v) ?? 0

/** One line of depth counters, for the runs list. */
function statsLine(s: OdysseusRunStats | undefined): string {
  if (!s) return ''
  return [
    `${num(s.sources_kept)}/${num(s.sources_read)} sources`,
    num(s.companies_deep_dived) ? `${num(s.companies_deep_dived)} deep-dived` : '',
    num(s.ideas_dropped_by_critic) ? `${num(s.ideas_dropped_by_critic)}/${num(s.ideas_challenged)} dropped` : '',
  ]
    .filter(Boolean)
    .join(' · ')
}

/** Counters only grow during a run, so when SSE and polling disagree the larger value is the newer one. */
function mergeStats(a?: OdysseusRunStats, b?: OdysseusRunStats): OdysseusRunStats {
  const out: Record<string, number> = {}
  for (const src of [a, b]) {
    if (!src) continue
    for (const [k, v] of Object.entries(src)) {
      const n = finite(v)
      if (n !== null) out[k] = Math.max(out[k] ?? 0, n)
    }
  }
  return out as OdysseusRunStats
}

function Stat({ value, label }: { value: string; label: string }) {
  return (
    <div className="od-run-stat">
      <b className="num">{value}</b>
      <span>{label}</span>
    </div>
  )
}

function Steps({ steps, step }: { steps: string[]; step: string }) {
  const [all, setAll] = useState(false)
  // The current step is the headline above; the list is what came before it, newest at the bottom.
  const full = step && steps[steps.length - 1] !== step ? [...steps, step] : steps
  const list = full.slice(0, -1)
  if (list.length === 0) return null
  const shown = all ? list : list.slice(-6)
  const offset = list.length - shown.length
  return (
    <>
      <ol className="od-run-steps" aria-label="Steps so far">
        {shown.map((t, i) => (
          <li key={offset + i}>
            {t}
          </li>
        ))}
      </ol>
      {list.length > 6 && (
        <button type="button" className="linkish od-run-more" onClick={() => setAll((v) => !v)}>
          {all ? 'Show fewer' : `Show all ${list.length}`}
        </button>
      )}
    </>
  )
}

/** Run buttons, or the live panel while a run is going; plus the recent runs list. */
export function OdysseusRunControls() {
  const { odysseusRun, setOdysseusRun, reloadAgents, toast } = useHub()
  const [runs, setRuns] = useState<OdysseusRun[] | null>(null)
  const [busy, setBusy] = useState<OdysseusMode | null>(null)
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])

  const loadRuns = useCallback(async (limit = 10) => {
    try {
      const r = await api.odysseusRuns(limit)
      if (alive.current && Array.isArray(r)) setRuns((cur) => (limit < 10 && cur ? [...r.slice(0, 1), ...cur.filter((x) => x.id !== r[0]?.id)] : r))
    } catch {
      /* the panel is best-effort; the buttons still work */
    }
  }, [])
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void loadRuns()
  }, [loadRuns])
  useHubEvents((name, d) => {
    if (name === 'resync' || (name === 'run' && d.agent === 'odysseus' && d.state !== 'progress')) void loadRuns()
  })

  const latest = runs?.[0] ?? null
  const polled = latest?.status === 'running' ? latest : null
  const active = !!(odysseusRun || polled)

  // Keep the rail and header in step when polling sees a run that SSE missed (or its end).
  useEffect(() => {
    if (!runs) return
    if (polled && !odysseusRun)
      setOdysseusRun({ run_id: polled.id, mode: polled.mode === 'deep' ? 'deep' : 'normal', started_at: polled.started_at ?? null, step: str(polled.current_step) })
    else if (!polled && odysseusRun && latest && odysseusRun.run_id !== null && String(odysseusRun.run_id) === String(latest.id)) setOdysseusRun(null)
  }, [runs, polled, latest, odysseusRun, setOdysseusRun])

  // SSE can drop on iPhone: poll while a run is active.
  useEffect(() => {
    if (!active) return
    const t = window.setInterval(() => void loadRuns(1), 5000)
    return () => window.clearInterval(t)
  }, [active, loadRuns])

  const now = useNow(1000, active)

  async function start(mode: OdysseusMode) {
    if (busy || active) return
    setBusy(mode)
    try {
      const r = await api.odysseusRun(mode)
      setOdysseusRun({ run_id: r?.run_id ?? null, mode, started_at: new Date().toISOString(), step: 'Starting' })
      void loadRuns()
      void reloadAgents()
    } catch (e) {
      if ((e as { status?: number }).status === 409) {
        toast('Already running', 'error')
        void loadRuns()
        void reloadAgents()
      } else if ((e as { status?: number }).status !== 401) toast((e as Error).message, 'error')
    } finally {
      setBusy(null)
    }
  }

  const mode = odysseusRun?.mode ?? (polled?.mode === 'deep' ? 'deep' : 'normal')
  const startedAt = odysseusRun?.started_at ?? polled?.started_at ?? null
  const startMs = when(startedAt)
  const elapsed = Number.isNaN(startMs) ? null : now - startMs
  const stats = mergeStats(polled?.stats, odysseusRun?.stats)
  const step = odysseusRun?.step || str(polled?.current_step)
  const steps = (polled?.steps ?? []).map((s) => str(s?.text)).filter(Boolean)
  const past = (runs ?? []).filter((r) => r.status !== 'running')
  const last = past[0] && past[0] === latest ? past[0] : null

  return (
    <section aria-label="Research runs" className="od-run-wrap">
      {active ? (
        <div className="od-run" role="status" aria-live="polite">
          <div className="od-run-top">
            <div className="status on">
              <i />
              <b>{modeName(mode)}</b>
            </div>
            <span className="num od-run-time" aria-label="Time so far">
              {elapsed === null ? '—' : clock(elapsed)}
            </span>
          </div>
          <p className="od-run-step">{step || 'Starting'}</p>
          <Steps steps={steps} step={step} />
          <div className="od-run-stats">
            <Stat value={`${num(stats.sources_read)} / ${num(stats.sources_kept)}`} label="Sources read / kept" />
            <Stat value={String(num(stats.primary_sources))} label="Primary sources" />
            <Stat value={String(num(stats.companies_deep_dived))} label="Companies deep-dived" />
            <Stat value={`${num(stats.ideas_challenged)} / ${num(stats.ideas_dropped_by_critic)}`} label="Ideas challenged / dropped" />
            <Stat value={String(num(stats.cards_created))} label="Cards created" />
          </div>
        </div>
      ) : (
        <>
          <div className="od-run-btns">
            <button type="button" className="btn btn-primary od-runbtn" disabled={busy !== null} onClick={() => void start('deep')}>
              <span>Run deep research</span>
              <small>5 steps · company deep-dive · critic · slower</small>
            </button>
            <button type="button" className="btn od-runbtn" disabled={busy !== null} onClick={() => void start('normal')}>
              <span>Run normal research</span>
              <small>quick scan</small>
            </button>
          </div>
          {last && (
            <p className={last.status === 'done' ? 'od-run-result' : 'od-run-result warn'}>
              {resultText(last)}
              {last.finished_at && <span className="od-run-ago"> · {timeAgo(last.finished_at)}</span>}
            </p>
          )}
        </>
      )}

      {past.length > 0 && (
        <details className="od-runs">
          <summary>
            <span>Recent runs</span>
            <span className="sec-meta num">{past.length}</span>
          </summary>
          <ul>
            {past.map((r) => (
              <li key={r.id}>
                <span className="od-runs-top">
                  <b>{r.mode === 'deep' ? 'Deep' : r.mode === 'normal' ? 'Normal' : 'Run'}</b>
                  <span className="od-mute">
                    {r.trigger === 'schedule' ? 'schedule' : 'you'} · {timeAgo(r.started_at)}
                  </span>
                  <span className={r.status === 'done' ? 'tag tag-ok' : 'tag'}>{r.status === 'done' ? 'Done' : r.status === 'paused' ? 'Paused' : r.status === 'failed' ? 'Failed' : str(r.status)}</span>
                </span>
                <span className="od-runs-line num">
                  {[minutesOf(r) ? `${minutesOf(r)} min` : '', statsLine(r.stats), cardsText(finite(r.stats?.cards_created))].filter(Boolean).join(' · ') || '—'}
                </span>
                {(r.status === 'paused' || r.status === 'failed') && str(r.note) && <span className="od-mute od-runs-note">{str(r.note)}</span>}
              </li>
            ))}
          </ul>
        </details>
      )}
    </section>
  )
}
