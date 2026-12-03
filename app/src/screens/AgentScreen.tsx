import { Navigate, useNavigate, useParams } from 'react-router-dom'
import { isTab, TABS, type AgentView } from '../agents'
import { minutesText } from '../runUtil'
import { useHub } from '../context/Hub'
import { useNow } from '../hooks/useNow'
import { parseDate } from '../util'
import { cx, hhmm, nextRunAt } from '../util'
import { Activity } from './Activity'
import { Brief } from './Brief'
import { Chat } from './Chat'
import { AgentSettings } from './Settings'

function statusLine(v: AgentView, working: boolean, research?: string): { text: string; on: boolean } {
  const d = v.data
  if (research) return { text: research, on: true }
  if (working) return { text: 'Working now', on: true }
  if (d?.paused) return { text: 'Paused', on: false }
  const next = d ? nextRunAt(d) : null
  if (!next && v.id === 'kairos') return { text: 'Runs when you ask', on: false }
  return { text: next ? `Next run ${hhmm(next)}` : 'Nothing scheduled', on: false }
}

export function AgentScreen({ views }: { views: AgentView[] }) {
  const { agent: id, tab } = useParams()
  const navigate = useNavigate()
  const { running, agents, odysseusRun } = useHub()
  const now = useNow(15000, !!odysseusRun)
  const view = views.find((v) => v.id === id)

  if (!view) return <Navigate to="/today" replace />

  if (!view.live) {
    // Before the hub list arrives every agent looks "not live"; do not flash "coming later" for Momus.
    if (view.backendId && !agents) return <div className="view" />
    return (
      <div className="view enter">
        <h1>{view.name}</h1>
        <div className="status">
          <i />
          {view.job}
        </div>
        <div className="body">
          <p>{view.description}</p>
          <p className="empty-line">Coming in a later wave.</p>
        </div>
      </div>
    )
  }

  if (!isTab(tab)) return <Navigate to={`/a/${view.id}/brief`} replace />
  const idx = TABS.findIndex((t) => t.id === tab)
  const working = !!view.backendId && running.has(view.backendId)
  const startMs = odysseusRun?.started_at ? parseDate(odysseusRun.started_at).getTime() : NaN
  const research =
    view.backendId === 'odysseus' && odysseusRun
      ? `Researching · ${odysseusRun.mode}${Number.isNaN(startMs) ? '' : ` · ${minutesText(now - startMs)}`}`
      : undefined
  const st = statusLine(view, working, research)
  const backendId = view.backendId!

  return (
    <div className={cx('view agent-view', tab === 'chat' && 'chat-mode')}>
      <div className="agent-head enter" key={view.id}>
        <h1>{view.name}</h1>
        <div className={cx('status', st.on && 'on')}>
          <i />
          {view.job} · {st.text}
        </div>
      </div>
      <div className="seg" role="tablist" aria-label={`${view.name} sections`}>
        <span className="ind" style={{ transform: `translateX(${idx * 100}%)` }} />
        {TABS.map((t) => (
          <button key={t.id} type="button" role="tab" aria-selected={t.id === tab} onClick={() => navigate(`/a/${view.id}/${t.id}`, { replace: true })}>
            {t.label}
          </button>
        ))}
      </div>
      <div className="tab-body enter" key={`${view.id}-${tab}`}>
        {tab === 'brief' && <Brief view={view} views={views} />}
        {tab === 'chat' && <Chat agentId={backendId} name={view.name} />}
        {tab === 'activity' && <Activity agentId={backendId} />}
        {tab === 'settings' && <AgentSettings agentId={backendId} />}
      </div>
    </div>
  )
}
