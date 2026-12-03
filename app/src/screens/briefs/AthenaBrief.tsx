import { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react'
import { api, type Brief, type CanvasToken } from '../../api'
import { records, cleanCourse, dayLabel, isRecord, relDue, timeOf } from '../../briefUtil'
import { ErrorNote, Loading } from '../../components/Bits'
import { CanvasTokenForm } from '../../components/CanvasTokenForm'
import { useBriefs } from '../../hooks/useBriefs'
import { cx, hhmm, parseDate, safeUrl, str, timeAgo, truncate } from '../../util'

interface Block {
  start?: string
  end?: string
  kind?: string
  title?: string
  url?: string
  location?: string
}
interface Deadline {
  id?: string
  title?: string
  course?: string
  due_at?: string
  url?: string
  submitted?: boolean
  points_possible?: number | null
}
interface Announcement {
  id?: number | string
  title?: string
  course?: string
  posted_at?: string
  url?: string
  snippet?: string
}
interface Grade {
  assignment?: string
  course?: string
  score?: number | null
  points_possible?: number | null
  grade?: string
  graded_at?: string
  url?: string
}
interface RadarItem {
  title?: string
  url?: string
  source?: string
  category?: string
  deadline?: string
  deadline_kind?: string
  location?: string
  online?: boolean
  why?: string
}

const DEADLINE_WORDS: Record<string, string> = {
  registration: 'Registration closes',
  submission: 'Submissions close',
  event_start: 'Starts',
}
const CATEGORY: Record<string, string> = {
  um_event: 'University event',
  scholarship: 'Scholarship',
  internship: 'Internship',
  competition: 'Competition',
  program: 'Programme',
}
function categoryLabel(c: string): string {
  if (!c) return ''
  return CATEGORY[c] ?? c.replace(/_/g, ' ').replace(/^./, (x) => x.toUpperCase())
}

function Linked({ url, children, className }: { url?: string; children: ReactNode; className?: string }) {
  const href = safeUrl(url)
  return href ? (
    <a className={cx('plain-link', className)} href={href} target="_blank" rel="noopener noreferrer">
      {children}
    </a>
  ) : (
    <span className={className}>{children}</span>
  )
}

/** Vertical timeline for today. The block that contains "now" is highlighted. */
function Timeline({ blocks }: { blocks: Block[] }) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    const t = window.setInterval(() => setNow(Date.now()), 60000)
    return () => window.clearInterval(t)
  }, [])
  const rows = useMemo(
    () =>
      blocks
        .filter((b) => b.start && b.end && !Number.isNaN(parseDate(b.start).getTime()))
        .map((b) => ({ ...b, s: parseDate(b.start!), e: parseDate(b.end!) }))
        .sort((a, b) => a.s.getTime() - b.s.getTime()),
    [blocks],
  )
  if (rows.length === 0) return <p className="empty-line">Nothing planned for today.</p>
  return (
    <ol className="tl">
      {rows.map((b, i) => {
        const current = b.s.getTime() <= now && now < b.e.getTime()
        const past = b.e.getTime() <= now
        const kind = b.kind === 'fixed' ? 'fixed' : b.kind === 'break' ? 'break' : 'study'
        const title = cleanCourse(b.title) || (kind === 'break' ? 'Break' : 'Untitled')
        return (
          <li key={i} className={cx('tl-item', `tl-${kind}`, current && 'tl-now', past && 'tl-past')} aria-current={current ? 'time' : undefined}>
            <span className="tl-time num">
              {timeOf(b.s)}
              <small>{timeOf(b.e)}</small>
            </span>
            <span className="tl-dot" aria-hidden="true" />
            <div className="tl-card">
              <span className="tl-kind">
                {current ? 'Now · ' : ''}
                {kind === 'fixed' ? 'Class or event' : kind === 'break' ? 'Break' : 'Study'}
              </span>
              {kind !== 'break' && (
                <Linked url={b.url} className="tl-title">
                  {title}
                </Linked>
              )}
              {kind === 'break' && title !== 'Break' && <span className="tl-title">{title}</span>}
              {b.location && <span className="tl-loc">{b.location}</span>}
            </div>
          </li>
        )
      })}
    </ol>
  )
}

function Deadlines({ items }: { items: Deadline[] }) {
  const groups = useMemo(() => {
    const rows = items
      .filter((d) => d.due_at && !Number.isNaN(parseDate(d.due_at).getTime()))
      .map((d) => ({ ...d, at: parseDate(d.due_at!) }))
      .sort((a, b) => a.at.getTime() - b.at.getTime())
    const out: Array<{ label: string; rows: typeof rows }> = []
    for (const r of rows) {
      const label = dayLabel(r.at)
      const g = out.find((x) => x.label === label)
      if (g) g.rows.push(r)
      else out.push({ label, rows: [r] })
    }
    return out
  }, [items])
  if (groups.length === 0) return <p className="empty-line">Nothing due in the next 7 days.</p>
  return (
    <div className="dl">
      {groups.map((g) => (
        <section key={g.label}>
          <h3 className="dl-day">{g.label}</h3>
          <ul className="list">
            {g.rows.map((d, i) => (
              <li key={d.id ?? i} className="item">
                <div className="item-main">
                  <Linked url={d.url} className="item-title">
                    {str(d.title) || 'Untitled'}
                  </Linked>
                  <span className="item-sub">{cleanCourse(d.course)}</span>
                </div>
                <div className="item-side">
                  <span className="num due">{relDue(d.at)}</span>
                  {d.submitted ? <span className="tag tag-ok">Submitted</span> : <span className="item-sub">Not submitted</span>}
                </div>
              </li>
            ))}
          </ul>
        </section>
      ))}
    </div>
  )
}

function Announcements({ items }: { items: Announcement[] }) {
  if (items.length === 0) return <p className="empty-line">No new announcements.</p>
  return (
    <ul className="list">
      {items.map((a, i) => (
        <li key={a.id ?? i} className="item item-col">
          <Linked url={a.url} className="item-title">
            {str(a.title) || 'Announcement'}
          </Linked>
          <span className="item-sub">
            {[cleanCourse(a.course), a.posted_at ? timeAgo(a.posted_at) : ''].filter(Boolean).join(' · ')}
          </span>
          {a.snippet && <p className="item-snip">{truncate(a.snippet, 220)}</p>}
        </li>
      ))}
    </ul>
  )
}

function num(n: number): string {
  return n.toLocaleString('en-GB', { maximumFractionDigits: 2 })
}
function Grades({ items }: { items: Grade[] }) {
  if (items.length === 0) return <p className="empty-line">No new grades.</p>
  return (
    <ul className="list">
      {items.map((g, i) => (
        <li key={i} className="item">
          <div className="item-main">
            <Linked url={g.url} className="item-title">
              {str(g.assignment) || 'Assignment'}
            </Linked>
            <span className="item-sub">{cleanCourse(g.course)}</span>
          </div>
          <div className="item-side">
            {typeof g.score === 'number' ? (
              <span className="num score">
                {num(g.score)}
                {typeof g.points_possible === 'number' && <span className="of"> / {num(g.points_possible)}</span>}
              </span>
            ) : (
              <span className="num score">{str(g.grade) || '—'}</span>
            )}
            {g.graded_at && <span className="item-sub">{timeAgo(g.graded_at)}</span>}
          </div>
        </li>
      ))}
    </ul>
  )
}

function Radar({ items }: { items: RadarItem[] }) {
  if (items.length === 0) return <p className="empty-line">No opportunities this week.</p>
  return (
    <ul className="list">
      {items.map((r, i) => {
        const d = r.deadline ? new Date(`${r.deadline}T12:00:00`) : null
        const when = d && !Number.isNaN(d.getTime()) ? d.toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short' }) : ''
        const word = DEADLINE_WORDS[str(r.deadline_kind)] ?? 'Date'
        const where = r.online ? 'Online' : str(r.location)
        const cat = categoryLabel(str(r.category))
        return (
          <li key={i} className="item item-col">
            <Linked url={r.url} className="item-title">
              {str(r.title) || 'Untitled'}
            </Linked>
            <span className="item-sub">
              {[cat, when && `${word} ${when}`, where].filter(Boolean).join(' · ')}
            </span>
            {r.why && <p className="item-snip">{r.why}</p>}
          </li>
        )
      })}
    </ul>
  )
}

export function AthenaBrief() {
  const { briefs, error, reload } = useBriefs('athena', 12, { markRead: true })
  const daily: Brief | undefined = briefs?.find((b) => b.kind === 'daily')
  const weekly: Brief | undefined = briefs?.find((b) => b.kind === 'weekly')
  const dData = isRecord(daily?.data) ? daily.data : {}
  const [token, setToken] = useState<CanvasToken | null>(null)
  const [renewing, setRenewing] = useState(false)

  const loadToken = useCallback(() => {
    api.canvasToken().then(setToken, () => undefined)
  }, [])
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    loadToken()
  }, [loadToken])

  const t: CanvasToken | null = token ?? (isRecord(dData.canvas_token) ? (dData.canvas_token as CanvasToken) : null)
  // The live token status wins over what the brief saw when it was written.
  const problem = token ? !!(token.expired || token.renew_soon) : dData.token_problem === true || !!(t?.expired || t?.renew_soon)
  const expired = t?.expired === true || (!token && dData.token_problem === true)
  const bannerText = expired
    ? 'Your Canvas token has expired. Athena cannot read your courses until you renew it.'
    : `Your Canvas token expires in ${t?.days_left ?? 'a few'} day${t?.days_left === 1 ? '' : 's'}.`
  const showBanner = problem

  const timeline = records<Block>(dData.timeline)
  const deadlines = records<Deadline>(dData.deadlines)
  const announcements = records<Announcement>(dData.announcements)
  const grades = records<Grade>(dData.grades)
  const radar = records<RadarItem>(isRecord(weekly?.data) ? weekly.data.items : [])
  const hasDaily = !!daily && !dData.token_problem

  return (
    <div className="body brief-view">
      {showBanner && (
        <div className="alert-card" role="alert">
          <p>{bannerText}</p>
          {!renewing ? (
            <button type="button" className="btn btn-primary" onClick={() => setRenewing(true)}>
              Renew Canvas token
            </button>
          ) : (
            <CanvasTokenForm
              autoFocus
              onSaved={(r) => {
                setToken(r)
                setRenewing(false)
                loadToken()
                void reload()
              }}
            />
          )}
        </div>
      )}
      {error && !briefs && <ErrorNote message={error} onRetry={() => void reload()} />}
      {!briefs && !error && <Loading />}
      {briefs && !hasDaily && !showBanner && <p className="empty-line">No daily brief yet. Athena writes one each morning.</p>}

      {briefs && (hasDaily || !showBanner) && (
        <>
          <p className="brief-meta">
            {daily ? (
              <>
                {str(daily.title) || 'Today'} · <span className="num">{hhmm(daily.created_at)}</span>
              </>
            ) : (
              'Today'
            )}
          </p>
          <h2 className="sec">
            <span>Today</span>
          </h2>
          <Timeline blocks={timeline} />
          <h2 className="sec">
            <span>Next 7 days</span>
          </h2>
          <Deadlines items={deadlines} />
          <h2 className="sec">
            <span>Announcements</span>
          </h2>
          <Announcements items={announcements} />
          <h2 className="sec">
            <span>Grades</span>
          </h2>
          <Grades items={grades} />
        </>
      )}

      <h2 className="sec">
        <span>Weekly radar</span>
        {weekly && <span className="sec-meta">{timeAgo(weekly.created_at)}</span>}
      </h2>
      {briefs && (weekly ? <Radar items={radar} /> : <p className="empty-line">The weekly radar has not run yet.</p>)}
    </div>
  )
}
