import { useEffect, useRef } from 'react'
import { useSearchParams } from 'react-router-dom'
import type { AgentView } from '../agents'
import { ApprovalHistory, ApprovalCard } from './Approvals'
import { NeedsYouRow, SectionTitle } from '../components/NeedsYou'
import { useHub } from '../context/Hub'
import { formatRun, parseDate } from '../util'
import { counterLabel } from './counters'
import { AthenaBrief } from './briefs/AthenaBrief'
import { HermesBrief } from './briefs/HermesBrief'
import { KairosBrief } from './briefs/KairosBrief'
import { OdysseusBrief } from './briefs/OdysseusBrief'

function jobLabel(job: string): string {
  if (job === 'draft_post') return 'Post draft'
  return job
}

/** Each agent has its own Brief view; the rest fall back to the generic one. */
export function Brief({ view, views }: { view: AgentView; views: AgentView[] }) {
  if (view.id === 'hermes') return <HermesBrief />
  if (view.id === 'athena') return <AthenaBrief />
  if (view.id === 'kairos') return <KairosBrief />
  if (view.id === 'odysseus') return <OdysseusBrief views={views} />
  return <GenericBrief view={view} views={views} />
}

function GenericBrief({ view, views }: { view: AgentView; views: AgentView[] }) {
  const { pending, dryRun, reloadPending, reloadAgents, toast } = useHub()
  const [params, setParams] = useSearchParams()
  const reviewId = Number(params.get('review')) || null
  const agent = view.data!
  const mine = pending.filter((p) => p.agent === agent.name)
  const cardRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (reviewId) cardRef.current?.scrollIntoView({ block: 'start', behavior: 'smooth' })
  }, [reviewId])

  const toggle = (id: number) => setParams(reviewId === id ? {} : { review: String(id) }, { replace: true })
  const counters = Object.entries(agent.counters ?? {})
  const runs = (
    agent.next_runs_detail?.length
      ? agent.next_runs_detail.map((r) => ({ at: r.at, label: jobLabel(r.job) }))
      : (agent.next_runs ?? []).map((at) => ({ at, label: '' }))
  )
    .sort((a, b) => parseDate(a.at).getTime() - parseDate(b.at).getTime())
    .slice(0, 4)

  return (
    <div className="body">
      {dryRun && agent.name === 'linkedin' && (
        <p className="notice-line" role="status">
          Dry run is on: nothing is sent to LinkedIn.
        </p>
      )}
      {agent.paused && (
        <p className="notice-line">
          {agent.name === 'linkedin'
            ? 'Paused. Resume in Settings to restore scheduled runs.'
            : 'Paused. Resume scheduled runs in Settings.'}
        </p>
      )}

      {counters.length > 0 && (
        <div className="limits">
          {counters.map(([kind, c]) => {
            const pct = c.cap_today ? Math.min(100, (c.today / c.cap_today) * 100) : 0
            return (
              <div key={kind}>
                <b className="num">
                  {c.today.toLocaleString()}
                  {c.cap_today != null && <span className="of"> / {c.cap_today.toLocaleString()}</span>}
                </b>
                <div
                  className="mbar"
                  role="progressbar"
                  aria-label={counterLabel(kind)}
                  aria-valuemin={0}
                  aria-valuemax={c.cap_today ?? undefined}
                  aria-valuenow={c.today}
                >
                  <i style={{ width: `${pct}%` }} />
                </div>
                <span>{counterLabel(kind)}</span>
              </div>
            )
          })}
        </div>
      )}

      <SectionTitle count={mine.length}>Needs you</SectionTitle>
      {mine.length === 0 && <p className="empty-line">Nothing needs you.</p>}
      {mine.map((a) => (
        <div key={a.id} ref={a.id === reviewId ? cardRef : undefined} className="review">
          <NeedsYouRow approval={a} views={views} expanded={a.id === reviewId} onClick={() => toggle(a.id)} />
          {a.id === reviewId && (
            <ApprovalCard
              approval={a}
              onUpdated={() => void reloadPending()}
              onSettled={(msg) => {
                toast(msg)
                setParams({}, { replace: true })
                void reloadPending()
                void reloadAgents()
              }}
            />
          )}
        </div>
      ))}

      {!agent.paused && runs.length > 0 && (
        <>
          <h2>
            <span>Next runs</span>
          </h2>
          <ul className="runlist">
            {runs.map((r, i) => (
              <li key={`${r.at}-${i}`}>
                <span>{r.label || 'Run'}</span>
                <span className="num">{formatRun(r.at).when}</span>
              </li>
            ))}
          </ul>
        </>
      )}

      <ApprovalHistory agentId={agent.name} />
    </div>
  )
}
