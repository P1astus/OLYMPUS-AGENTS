import { useCallback, useEffect, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { api, type Approval, type Brief, type OdysseusHistoryItem, type OdysseusHistoryType, type OpportunityRow } from '../../api'
import type { AgentView } from '../../agents'
import { ErrorNote, Loading } from '../../components/Bits'
import { Markdown } from '../../components/Markdown'
import { NeedsYouRow, SectionTitle } from '../../components/NeedsYou'
import { OutcomePicker } from '../../components/OdysseusCards'
import { OdysseusBuilds } from '../../components/OdysseusBuilds'
import { OdysseusRunControls } from '../../components/OdysseusRun'
import { useHub, useHubEvents } from '../../context/Hub'
import { useBriefs } from '../../hooks/useBriefs'
import { asArray, isRecord, records } from '../../briefUtil'
import { euros, finite, outcomeLabel } from '../../odysseusUtil'
import { parseDate, safeUrl, str, timeAgo, truncate } from '../../util'
import { domain } from '../../briefUtil'
import { ApprovalCard } from '../Approvals'

/* ---------- reading the brief data defensively ---------- */

type Rec = Record<string, unknown>
const dataOf = (b: Brief): Rec => (isRecord(b.data) ? b.data : {})
/** First brief (newest first) for which `pick` finds something. */
function firstWith<T>(briefs: Brief[], pick: (d: Rec) => T | null): { value: T; brief: Brief } | null {
  for (const brief of briefs) {
    const value = pick(dataOf(brief))
    if (value !== null) return { value, brief }
  }
  return null
}

const score = (v: number | null) => (v === null ? '—' : v.toFixed(2))

function Money({ money, nightScore }: { money: Rec; nightScore: number | null }) {
  const profit = finite(money.profit_28d_eur)
  const metric = finite(money.money_metric)
  const milestones = records<Rec>(money.milestones)
  return (
    <>
      <div className="od-money">
        <div className="od-profit">
          <span className="od-k">Profit, last {finite(money.window_days) ?? 28} days</span>
          <b className="num od-profit-v">{euros(profit, { compactFrom: 1e7 })}</b>
        </div>
        <div className="od-stat">
          <b className="num">{score(metric)}</b>
          <span>Money metric</span>
        </div>
        <div className="od-stat">
          <b className="num">{score(nightScore)}</b>
          <span>Night score</span>
        </div>
      </div>
      {milestones.length > 0 && (
        <ul className="od-miles">
          {milestones.slice(-3).map((m, i) => (
            <li key={i}>
              <i className="dot" aria-hidden="true" />
              {str(m.note) || outcomeLabel(str(m.milestone)) || 'Milestone'}
            </li>
          ))}
        </ul>
      )}
    </>
  )
}

function OpportunityListRow({ row, onChanged, onReview }: { row: OpportunityRow; onChanged: () => void; onReview: (id: number) => void }) {
  const name = str(row.business?.name) || 'Unnamed business'
  const place = [str(row.business?.city), str(row.business?.country)].filter(Boolean).join(', ')
  const outcomes = asArray<{ outcome?: unknown }>(row.outcomes).map((o) => str(o?.outcome)).filter(Boolean)
  const last = outcomes[outcomes.length - 1]
  const pending = row.status === 'pending'
  const ev = finite(row.earnings?.expected_value_eur_12m)
  // Owner: lead with what a "yes" is worth (first year), then the chance; fall back to the average.
  const setup = finite(row.earnings?.setup_fee_eur)
  const monthly = finite(row.earnings?.monthly_eur)
  const prob = finite(row.earnings?.probability)
  const ifYes = setup !== null || monthly !== null ? (setup ?? 0) + 12 * (monthly ?? 0) : null
  const chancePct = prob === null ? null : Math.round(prob > 1 ? prob : prob * 100)
  const sub = [str(row.offer?.name), place].filter(Boolean).join(' · ')
  const STATUS: Record<string, string> = { rejected: 'Turned down', declined: 'They declined', sent: 'Sent' }
  const status = pending ? 'Needs you' : last ? outcomeLabel(last) : (STATUS[str(row.status)] ?? 'Sent')
  const when = row.sent_at ? `Sent ${timeAgo(row.sent_at)}` : ''

  const head = (
    <>
      <span className="od-row-main">
        <span className="od-row-name">{name}</span>
        {sub && <span className="od-row-sub">{sub}</span>}
        <span className="od-row-sub">
          {ifYes !== null ? (
            <>
              <span className="num">{euros(ifYes)}</span> if they say yes
              {chancePct !== null && (
                <>
                  {' · '}
                  <span className="num">{chancePct}%</span> chance
                </>
              )}
            </>
          ) : (
            ev !== null && <span className="num">{euros(ev)} expected</span>
          )}
          {(ifYes !== null || ev !== null) && when && ' · '}
          {when}
        </span>
      </span>
      <span className={pending ? 'tag tag-ok' : 'tag'}>{status}</span>
    </>
  )

  if (pending && row.approval_id) {
    return (
      <li>
        <button type="button" className="od-row od-row-btn" onClick={() => onReview(row.approval_id as number)}>
          {head}
        </button>
      </li>
    )
  }
  return (
    <li>
      <details className="od-row-wrap">
        <summary className="od-row">{head}</summary>
        <div className="od-row-body">
          <OutcomePicker opportunityId={row.opportunity_id} outcomes={outcomes} onRecorded={onChanged} />
        </div>
      </details>
    </li>
  )
}

function Portfolio({ rows }: { rows: Rec[] }) {
  const [all, setAll] = useState(false)
  const shown = all ? rows : rows.slice(0, 6)
  return (
    <>
      <ul className="od-ideas">
        {shown.map((r, i) => {
          const perHour = finite(r.expected_profit_per_owner_hour)
          const stage = str(r.stage)
          return (
            <li key={finite(r.id) ?? i}>
              <span className="od-idea-t">{str(r.title) || 'Untitled idea'}</span>
              <span className="od-idea-m">
                {stage && <span className="tag">{stage}</span>}
                <span className="num od-idea-v">{perHour === null ? '—' : `${euros(perHour)}/h`}</span>
              </span>
            </li>
          )
        })}
      </ul>
      {rows.length > 6 && (
        <button type="button" className="linkish" onClick={() => setAll((v) => !v)}>
          {all ? 'Show fewer' : `Show all ${rows.length}`}
        </button>
      )}
    </>
  )
}

function lessonSide(text: string): 'works' | 'fails' {
  return /more often (dropped|unanswered)/i.test(text) ? 'fails' : 'works'
}

function Lessons({ added, retired }: { added: Rec[]; retired: Rec[] }) {
  const works = added.filter((l) => lessonSide(str(l.text)) === 'works')
  const fails = added.filter((l) => lessonSide(str(l.text)) === 'fails')
  const group = (title: string, rows: Rec[]) =>
    rows.length > 0 && (
      <div className="od-lessons">
        <h3>{title}</h3>
        <ul>
          {rows.map((l, i) => (
            <li key={finite(l.id) ?? i}>{str(l.text)}</li>
          ))}
        </ul>
      </div>
    )
  return (
    <>
      {group('What works', works)}
      {group("What doesn't", fails)}
      {group('Retired', retired)}
    </>
  )
}

function Experiment({ exp, notes }: { exp: Rec | null; notes: string[] }) {
  const status = str(exp?.status)
  const base = finite(exp?.baseline_score)
  const result = finite(exp?.result_score)
  return (
    <div className="od-exp">
      {exp && (
        <>
          <div className="od-exp-top">
            <span className="od-exp-knob">{str(exp.knob).replace(/_/g, ' ') || 'Experiment'}</span>
            {status && <span className="tag">{status}</span>}
          </div>
          {str(exp.hypothesis) && <p>{str(exp.hypothesis)}</p>}
          {str(exp.expected_effect) && <p className="od-mute">Expected: {str(exp.expected_effect)}</p>}
          {base !== null && (
            <p className="od-mute">
              {result === null ? 'Baseline score ' : 'Score '}
              <span className="num">{score(base)}</span>
              {result !== null && (
                <>
                  {' to '}
                  <span className="num">{score(result)}</span> (<span className="num">{result - base >= 0 ? '+' : '−'}{Math.abs(result - base).toFixed(2)}</span>)
                </>
              )}
            </p>
          )}
        </>
      )}
      {notes.map((n, i) => (
        <p key={i} className="od-mute">
          {n}
        </p>
      ))}
    </div>
  )
}

/* ---------- history ---------- */

const HISTORY_FILTERS: Array<{ id: OdysseusHistoryType; label: string }> = [
  { id: 'all', label: 'All' },
  { id: 'ideas', label: 'Ideas' },
  { id: 'cards', label: 'Cards' },
  { id: 'outcomes', label: 'Outcomes' },
  { id: 'learning', label: 'Learning' },
]
const HISTORY_PAGE = 30
const typeLabel = (t: string) => (t ? t.charAt(0).toUpperCase() + t.slice(1).replace(/_/g, ' ') : 'Event')

function dayLabel(iso: string): string {
  const d = parseDate(iso)
  if (Number.isNaN(d.getTime())) return 'Earlier'
  const start = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime()
  const diff = Math.round((start(new Date()) - start(d)) / 86400000)
  if (diff === 0) return 'Today'
  if (diff === 1) return 'Yesterday'
  return d.toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short', ...(d.getFullYear() !== new Date().getFullYear() ? { year: 'numeric' } : {}) })
}

function HistoryRow({ item }: { item: OdysseusHistoryItem }) {
  const [open, setOpen] = useState(false)
  const detail = str(item.detail)
  const status = str(item.status)
  const links = asArray<{ title?: unknown; url?: unknown }>(item.links)
    .map((l) => ({ title: str(l?.title), url: safeUrl(l?.url) }))
    .filter((l): l is { title: string; url: string } => !!l.url)
    .slice(0, 4)
  const time = parseDate(item.at).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' })
  const body = (
    <>
      <span className="od-h-top">
        <span className="od-h-type">{typeLabel(str(item.type))}</span>
        <span className="od-h-time num">{time}</span>
        {status && <span className="tag">{status}</span>}
      </span>
      <span className="od-h-title">{str(item.title) || 'Untitled'}</span>
      {detail && <span className={open ? 'od-h-detail od-h-open' : 'od-h-detail'}>{detail}</span>}
    </>
  )
  return (
    <li className="od-h-item">
      {detail ? (
        <button type="button" className="od-h-main od-h-btn" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
          {body}
        </button>
      ) : (
        <div className="od-h-main">{body}</div>
      )}
      {links.length > 0 && (
        <p className="opp-srcs od-h-links">
          {/* One link per website: several pages of the same site would look like duplicates. */}
          {links.filter((l, i, all) => all.findIndex((m) => (domain(m.url) || m.url) === (domain(l.url) || l.url)) === i).map((l, i) => (
            <a key={i} href={l.url} target="_blank" rel="noopener noreferrer" className="opp-src">
              {domain(l.url) || l.title || 'Link'}
            </a>
          ))}
        </p>
      )}
    </li>
  )
}

function History() {
  const [type, setType] = useState<OdysseusHistoryType>('all')
  const [items, setItems] = useState<OdysseusHistoryItem[] | null>(null)
  const [more, setMore] = useState(false)
  const [loadingMore, setLoadingMore] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const seq = useRef(0)

  const load = useCallback(async (t: OdysseusHistoryType, before?: string) => {
    const mine = ++seq.current
    if (before) setLoadingMore(true)
    else setItems(null)
    try {
      const r = await api.odysseusHistory(t, before, HISTORY_PAGE)
      if (mine !== seq.current) return
      const rows = Array.isArray(r) ? r.filter((x) => isRecord(x) && str(x.at)) : []
      setItems((cur) => (before && cur ? [...cur, ...rows] : rows))
      setMore(rows.length >= HISTORY_PAGE)
      setErr(null)
    } catch (e) {
      if (mine === seq.current && (e as { status?: number }).status !== 401) {
        setErr((e as Error).message)
        if (!before) setItems([])
      }
    } finally {
      if (mine === seq.current) setLoadingMore(false)
    }
  }, [])
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load(type)
  }, [type, load])

  const groups: Array<{ day: string; rows: OdysseusHistoryItem[] }> = []
  for (const it of items ?? []) {
    const day = dayLabel(it.at)
    const last = groups[groups.length - 1]
    if (last && last.day === day) last.rows.push(it)
    else groups.push({ day, rows: [it] })
  }
  const lastAt = items && items.length ? items[items.length - 1].at : undefined

  return (
    <section aria-label="History">
      <h2 className="sec">
        <span>History</span>
      </h2>
      <div className="od-h-chips" role="group" aria-label="Filter history">
        {HISTORY_FILTERS.map((f) => (
          <button key={f.id} type="button" className="ochip" aria-pressed={type === f.id} onClick={() => setType(f.id)}>
            {f.label}
          </button>
        ))}
      </div>
      {err && <ErrorNote message={err} onRetry={() => void load(type)} />}
      {!items && !err && <Loading />}
      {items && items.length === 0 && !err && <p className="empty-line">Nothing yet — Odysseus’s first research runs tonight.</p>}
      {groups.map((g) => (
        <div key={g.day} className="od-h-day">
          <h3 className="od-h-dayname">{g.day}</h3>
          <ul className="od-h-list">
            {g.rows.map((it, i) => (
              <HistoryRow key={`${it.at}:${it.type}:${i}`} item={it} />
            ))}
          </ul>
        </div>
      ))}
      {items && more && (
        <button type="button" className="linkish od-h-more" disabled={loadingMore} onClick={() => void load(type, lastAt)}>
          {loadingMore ? 'Loading…' : 'Load more'}
        </button>
      )}
    </section>
  )
}

/* ---------- the view ---------- */

export function OdysseusBrief({ views }: { views: AgentView[] }) {
  const { pending, reloadPending, reloadAgents, toast } = useHub()
  const [params, setParams] = useSearchParams()
  const reviewId = Number(params.get('review')) || null
  const { briefs, error, reload } = useBriefs('odysseus', 12, { markRead: true })
  const cardRef = useRef<HTMLDivElement>(null)

  const [rows, setRows] = useState<OpportunityRow[] | null>(null)
  const [rowsError, setRowsError] = useState<string | null>(null)
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])
  const loadRows = useCallback(async () => {
    try {
      const r = await api.opportunities('all')
      if (!alive.current) return
      setRows(Array.isArray(r) ? r : [])
      setRowsError(null)
    } catch (e) {
      if (alive.current && (e as { status?: number }).status !== 401) setRowsError((e as Error).message)
    }
  }, [])
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void loadRows()
  }, [loadRows])
  useHubEvents((name) => {
    if (name === 'approval' || name === 'resync') void loadRows()
  })

  // Cards the owner just confirmed as sent stay on screen so outcomes can be marked in place.
  const [sent, setSent] = useState<Approval[]>([])
  const mine = pending.filter((p) => p.agent === 'odysseus')
  const cards = [...mine, ...sent.filter((s) => !mine.some((m) => m.id === s.id))]

  useEffect(() => {
    if (reviewId) cardRef.current?.scrollIntoView({ block: 'start', behavior: 'smooth' })
  }, [reviewId])

  const open = (id: number) => setParams({ review: String(id) }, { replace: true })
  const toggle = (id: number) => setParams(reviewId === id ? {} : { review: String(id) }, { replace: true })

  const shownOpportunityIds = new Set(cards.map((c) => finite(c.payload.opportunity_id)).filter((v): v is number => v !== null))
  const listRows = (rows ?? []).filter((r) => !shownOpportunityIds.has(r.opportunity_id))

  const list = briefs ?? []
  const withData = list.filter((b) => isRecord(b.data) && Object.keys(b.data).length > 0)
  const money = firstWith(list, (d) => (isRecord(d.money) ? d.money : null))
  const card = firstWith(list, (d) => (isRecord(d.scorecard) && finite(d.scorecard.score) !== null ? (d.scorecard as Rec) : null))
  const portfolio = firstWith(list, (d) => {
    const r = records<Rec>(d.portfolio)
    return r.length ? r : null
  })
  const lessons = firstWith(list, (d) => {
    if (!isRecord(d.lessons)) return null
    const added = records<Rec>(d.lessons.added)
    const retired = records<Rec>(d.lessons.retired)
    return added.length || retired.length ? { added, retired } : null
  })
  const experiment = firstWith(list, (d) => (isRecord(d.experiment) ? d.experiment : null))
  const notes = firstWith(list, (d) => {
    const n = Array.isArray(d.experiment_notes) ? d.experiment_notes.map((x) => str(x)).filter(Boolean) : str(d.experiment_notes) ? [str(d.experiment_notes)] : []
    return n.length ? n : null
  })
  const latest = list[0]
  const noData = withData.length === 0

  return (
    <div className="body brief-view od">
      <OdysseusRunControls />
      <OdysseusBuilds />
      <SectionTitle count={cards.length}>Needs you</SectionTitle>
      {cards.length === 0 && <p className="empty-line">Nothing needs you.</p>}
      {cards.map((a) => {
        const isSent = sent.some((s) => s.id === a.id)
        const expanded = a.id === reviewId || isSent
        return (
          <div key={a.id} ref={a.id === reviewId ? cardRef : undefined} className="review">
            <NeedsYouRow approval={a} views={views} expanded={expanded} onClick={() => toggle(a.id)} />
            {expanded && (
              <ApprovalCard
                key={`${a.id}:${JSON.stringify(a.payload.draft ?? '')}`}
                approval={a}
                onSent={(done) => {
                  setSent((cur) => [...cur.filter((c) => c.id !== done.id), done])
                  void reloadPending()
                  void loadRows()
                }}
                onUpdated={(next) => {
                  void reloadPending()
                  if (next.id !== a.id) open(next.id)
                }}
                onSettled={(msg) => {
                  toast(msg)
                  setParams({}, { replace: true })
                  void reloadPending()
                  void reloadAgents()
                  void loadRows()
                  void reload()
                }}
              />
            )}
          </div>
        )
      })}

      {error && !briefs && <ErrorNote message={error} onRetry={() => void reload()} />}
      {!briefs && !error && <Loading />}

      {money && (
        <>
          <h2 className="sec">
            <span>Money</span>
            <span className="sec-meta">{timeAgo(money.brief.created_at)}</span>
          </h2>
          <Money money={money.value} nightScore={finite(card?.value.score)} />
        </>
      )}

      <h2 className="sec">
        <span>Opportunities</span>
        {rows && <span className="sec-meta num">{listRows.length}</span>}
      </h2>
      {rowsError && !rows && <ErrorNote message={rowsError} onRetry={() => void loadRows()} />}
      {!rows && !rowsError && <Loading />}
      {rows && listRows.length === 0 && <p className="empty-line">{cards.length ? 'Nothing else yet.' : 'No opportunities yet. Odysseus proposes them after a night of research.'}</p>}
      {listRows.length > 0 && (
        <ul className="od-list">
          {listRows.map((r) => (
            <OpportunityListRow key={r.opportunity_id} row={r} onChanged={() => void loadRows()} onReview={open} />
          ))}
        </ul>
      )}

      {portfolio && (
        <>
          <h2 className="sec">
            <span>Ideas</span>
            <span className="sec-meta">Expected profit per hour</span>
          </h2>
          <Portfolio rows={portfolio.value} />
        </>
      )}

      {lessons && (
        <>
          <h2 className="sec">
            <span>Lessons</span>
            <span className="sec-meta">{timeAgo(lessons.brief.created_at)}</span>
          </h2>
          <Lessons added={lessons.value.added} retired={lessons.value.retired} />
        </>
      )}

      {(experiment || notes) && (
        <>
          <h2 className="sec">
            <span>Experiment</span>
          </h2>
          <Experiment exp={experiment?.value ?? null} notes={notes?.value ?? []} />
        </>
      )}

      {briefs && noData && latest && (
        <>
          <h2 className="sec">
            <span>{latest.title || 'Latest report'}</span>
            <span className="sec-meta">{timeAgo(latest.created_at)}</span>
          </h2>
          {latest.summary && <p className="od-mute">{truncate(latest.summary, 400)}</p>}
          <Markdown text={latest.body ?? ''} />
        </>
      )}
      {briefs && list.length === 0 && <p className="empty-line">No reports yet. The first night report appears after Odysseus has run.</p>}

      {briefs && !noData && latest?.body && (
        <details className="od-full">
          <summary>Full report · {latest.title || 'Latest'}</summary>
          <Markdown text={latest.body} />
        </details>
      )}

      <History />
    </div>
  )
}
