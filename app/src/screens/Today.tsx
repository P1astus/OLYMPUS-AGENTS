import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import type { AgentView } from '../agents'
import { Orb } from '../components/Orb'
import { NeedsYouRow, SectionTitle } from '../components/NeedsYou'
import { useHub } from '../context/Hub'
import { useBriefs } from '../hooks/useBriefs'
import { timeAgo } from '../util'

function greeting(h: number) {
  return h < 12 ? 'Good morning' : h < 18 ? 'Good afternoon' : 'Good evening'
}
function names(list: string[]) {
  return list.length <= 1 ? (list[0] ?? '') : `${list.slice(0, -1).join(', ')} and ${list[list.length - 1]}`
}

export function Today({ views }: { views: AgentView[] }) {
  const { pending, running, agents, agentsError } = useHub()
  const { briefs, error } = useBriefs(undefined, 6)
  const navigate = useNavigate()
  const [hour, setHour] = useState(() => new Date().getHours())
  useEffect(() => {
    const t = window.setInterval(() => setHour(new Date().getHours()), 60000)
    return () => window.clearInterval(t)
  }, [])

  const n = pending.length
  const working = views.filter((v) => v.backendId && running.has(v.backendId)).map((v) => v.name)
  const paused = views.filter((v) => v.data?.paused).map((v) => v.name)
  const status = working.length
    ? `${names(working)} ${working.length > 1 ? 'are' : 'is'} working.`
    : paused.length
      ? `${names(paused)} ${paused.length > 1 ? 'are' : 'is'} paused.`
      : 'All quiet.'

  return (
    <div className="view enter">
      <h1>{greeting(hour)}</h1>
      <p className="lede">
        <b>{n === 0 ? 'Nothing needs you.' : `${n} ${n === 1 ? 'thing needs' : 'things need'} you.`}</b> {status}
      </p>

      <SectionTitle count={n}>Needs you</SectionTitle>
      {n === 0 ? (
        <p className="empty-line">Drafts and approvals appear here when an agent has something for you.</p>
      ) : (
        pending.map((a) => {
          const v = views.find((x) => x.backendId === a.agent)
          return <NeedsYouRow key={a.id} approval={a} views={views} onClick={() => navigate(`/a/${v?.id ?? 'momus'}/brief?review=${a.id}`)} />
        })
      )}

      <h2>
        <span>Latest</span>
      </h2>
      {error && !briefs && <p className="empty-line">{error}</p>}
      {!agents && agentsError && <p className="empty-line">{agentsError}</p>}
      <div className="feed">
        {(briefs ?? []).map((b) => {
          const v = views.find((x) => x.backendId === b.agent)
          const unread = !b.read_at
          return (
            <button key={b.id} type="button" className="brief" onClick={() => navigate(`/a/${v?.id ?? b.agent}/brief`)}>
              <div className="bh">
                {v ? <Orb agent={v} size={22} working={!!v.backendId && running.has(v.backendId)} /> : <i className="orb soon" style={{ ['--s' as string]: '22px' }} aria-hidden="true" />}
                <b>{v?.name ?? b.agent}</b>
                {unread && <i className="unread" role="img" aria-label="Unread" />}
                <time className="num" dateTime={b.created_at}>
                  {timeAgo(b.created_at)}
                </time>
              </div>
              <p className="brief-title">{b.title || 'Brief'}</p>
              {b.summary && <p className="brief-sum">{b.summary}</p>}
            </button>
          )
        })}
        {briefs && briefs.length === 0 && <p className="empty-line">Briefs from your agents appear here once they have run.</p>}
        {!briefs && !error && <p className="empty-line">Loading…</p>}
      </div>
    </div>
  )
}
