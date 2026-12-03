import { Fragment, useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { api, type Action, type Agent, type Counter, type LlmLimitWindow, type LlmUsage } from '../api'
import { EmptyState, ErrorNote, Loading, Pill } from '../components/Bits'
import { CloseIcon, kindIcon } from '../components/Icons'
import { useHub, useHubEvents } from '../context/Hub'
import { compactNumber, cx, formatReset, formatRun, safeUrl, str, timeAgo, truncate } from '../util'

const PAGE = 30

function mergeById(fresh: Action[], existing: Action[]): Action[] {
  const map = new Map<number, Action>()
  for (const a of existing) map.set(a.id, a)
  for (const a of fresh) map.set(a.id, a)
  return [...map.values()].sort((a, b) => b.id - a.id)
}

interface Yielded {
  key: string
  agent: string
  job: string
  reason: string
}

export function Activity({ agentId }: { agentId: string }) {
  const { agents, agentsError, reloadAgents } = useHub()
  const filter = agentId
  const mine = agents?.filter((a) => a.name === agentId)
  const [items, setItems] = useState<Action[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [more, setMore] = useState(true)
  const [loadingMore, setLoadingMore] = useState(false)
  const [, tick] = useState(0)
  const sentinel = useRef<HTMLDivElement>(null)
  const busy = useRef(false)
  const hasLoaded = useRef(false)

  const fetchFirst = useCallback(async () => {
    try {
      const first = await api.activity({ agent: filter || undefined, limit: PAGE })
      setItems((cur) => (cur ? mergeById(first, cur) : first))
      if (!hasLoaded.current) {
        hasLoaded.current = true
        setMore(first.length === PAGE)
      }
      setError(null)
    } catch (e) {
      if ((e as { status?: number }).status !== 401) setError((e as Error).message)
    }
  }, [filter])

  // reset when the filter changes
  useEffect(() => {
    hasLoaded.current = false
    setItems(null)
    setMore(true)
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void fetchFirst()
  }, [fetchFirst])

  // keep "x ago" fresh
  useEffect(() => {
    const t = window.setInterval(() => tick((n) => n + 1), 30000)
    return () => window.clearInterval(t)
  }, [])

  const loadMore = useCallback(async () => {
    if (busy.current || !items?.length || !more) return
    busy.current = true
    setLoadingMore(true)
    try {
      const last = items[items.length - 1].id
      const page = await api.activity({ agent: filter || undefined, limit: PAGE, before_id: last })
      setItems((cur) => mergeById(page, cur ?? []))
      setMore(page.length === PAGE)
    } catch (e) {
      if ((e as { status?: number }).status !== 401) setError((e as Error).message)
    } finally {
      busy.current = false
      setLoadingMore(false)
    }
  }, [items, filter, more])

  useEffect(() => {
    const el = sentinel.current
    if (!el) return
    const io = new IntersectionObserver((es) => es[0].isIntersecting && void loadMore(), { rootMargin: '300px' })
    io.observe(el)
    return () => io.disconnect()
  }, [loadMore])

  const [yielded, setYielded] = useState<Yielded[]>([])
  useHubEvents((name, data) => {
    if (name === 'action' || name === 'resync') void fetchFirst()
    if (name === 'run') {
      const agent = str(data.agent)
      const job = str(data.job)
      const key = `${agent}:${job}`
      if (data.state === 'yielded') {
        setYielded((cur) => [...cur.filter((y) => y.key !== key), { key, agent, job, reason: str(data.reason) }].slice(-3))
      } else {
        // a later run of the same job supersedes an old "skipped" notice
        setYielded((cur) => (cur.some((y) => y.key === key) ? cur.filter((y) => y.key !== key) : cur))
      }
    }
  })

  return (
    <div className="screen">
      {agentsError && !agents && <ErrorNote message={agentsError} onRetry={() => void reloadAgents()} />}
      {yielded.map((y) => (
        <div key={y.key} className="notice" role="status">
          <div>
            <strong>
              Session skipped — your Codex usage is high
            </strong>
            <span>
              {[y.agent && (y.job ? `${y.agent} · ${y.job}` : y.agent), y.reason].filter(Boolean).join(' — ')}
            </span>
          </div>
          <button
            type="button"
            className="icon-btn"
            aria-label="Dismiss notice"
            onClick={() => setYielded((cur) => cur.filter((x) => x.key !== y.key))}
          >
            <CloseIcon />
          </button>
        </div>
      ))}
      {mine?.map((a) => (
        <Fragment key={a.name}>
          <AgentSummary agent={a} />
          <AiUsage agent={a} />
        </Fragment>
      ))}

      <div className="section-head">
        <h2>Timeline</h2>
      </div>
      {error && <ErrorNote message={error} onRetry={() => void fetchFirst()} />}
      {!items && !error && <Loading />}
      {items?.length === 0 && <EmptyState title="No activity yet" hint="Actions your agents take will show up here." />}
      <ul className="timeline">
        {items?.map((a) => (
          <ActionRow key={a.id} a={a} />
        ))}
      </ul>
      <div ref={sentinel} className="sentinel" aria-hidden="true" />
      {loadingMore && <Loading />}
      {items && items.length > 0 && !more && <p className="center-note hint">That's everything.</p>}
    </div>
  )
}

function jobLabel(job: string): string | undefined {
  if (job === 'engage') return 'Session'
  if (job === 'draft_post') return 'Post draft'
  return job || undefined
}

function AgentSummary({ agent }: { agent: Agent }) {
  const entries = Object.entries(agent.counters ?? {})
  const next: { at: string; label?: string }[] = (
    agent.next_runs_detail?.length
      ? agent.next_runs_detail.map((r) => ({ at: r.at, label: jobLabel(r.job) }))
      : (agent.next_runs ?? []).map((at) => ({ at }))
  ).slice(0, 4)
  return (
    <section className="card" aria-label={`${agent.title} today`}>
      <header className="card-head">
        <h2>{agent.title}</h2>
        {agent.paused ? <Pill tone="warn">Paused</Pill> : <Pill tone="ok">Active</Pill>}
      </header>
      {entries.length === 0 && <p className="hint">No counters yet.</p>}
      {entries.map(([kind, c]) => (
        <Meter key={kind} kind={kind} c={c} />
      ))}
      <div className="next">
        <h3>Next runs</h3>
        {agent.paused ? (
          <p className="hint">Paused — scheduled runs are skipped.</p>
        ) : next.length === 0 ? (
          <p className="hint">Nothing scheduled.</p>
        ) : (
          <ul className="runs">
            {next.map((r, i) => {
              const f = formatRun(r.at)
              return (
                <li key={`${r.at}-${i}`}>
                  <span>{r.label ? `${r.label} · ${f.when}` : f.when}</span>
                  <span className="hint">{f.rel}</span>
                </li>
              )
            })}
          </ul>
        )}
      </div>
    </section>
  )
}

const PROVIDER_NAMES: Record<string, string> = { codex: 'Codex', openai: 'OpenAI', gemini: 'Gemini' }
const providerName = (p: string) => PROVIDER_NAMES[p.toLowerCase()] ?? p
const titleCase = (s: string) => (s ? s[0].toUpperCase() + s.slice(1) : s)

function AiUsage({ agent }: { agent: Agent }) {
  const llm = agent.status?.llm
  if (!llm) return null
  const usage = llm.usage
  if (!usage) {
    // other providers: no usage numbers, just say which model is in use
    return (
      <p className="hint ai-line">
        AI: {llm.provider}
        {llm.model ? ` · ${llm.model}` : ''}
      </p>
    )
  }
  const limits = usage.limits
  const plan = limits?.plan_type
  const title = `AI usage · ${providerName(llm.provider)}${plan ? ` (${titleCase(plan)})` : ''}`
  return (
    <section className="card" aria-label={`${agent.title} AI usage`}>
      <header className="card-head">
        <h2>{title}</h2>
        <span className="hint">{agent.title}</span>
      </header>
      {limits ? (
        <>
          <UsageWindow label="5-hour window" w={limits.primary} threshold={usage.yield?.['5h']} stale={limits.stale} />
          <UsageWindow label="Weekly" w={limits.secondary} threshold={usage.yield?.weekly} stale={limits.stale} />
          <p className="hint">Covers your whole ChatGPT plan, including your own use.</p>
        </>
      ) : (
        <p className="hint">No usage data yet — appears after the first run.</p>
      )}
      <AgentWeek usage={usage} />
      {llm.model && <p className="hint">Model: {llm.model}</p>}
    </section>
  )
}

function AgentWeek({ usage }: { usage: LlmUsage }) {
  if (usage.runs_7d == null) return null
  const runs = `${usage.runs_7d} ${usage.runs_7d === 1 ? 'run' : 'runs'}`
  const tokens = usage.tokens_7d != null ? ` · ${compactNumber(usage.tokens_7d)} tokens` : ''
  const cached = usage.tokens_7d != null && usage.cached_7d ? ` (${compactNumber(usage.cached_7d)} cached)` : ''
  return (
    <p className="hint">
      Agent this week: {runs}
      {tokens}
      {cached}
    </p>
  )
}

function UsageWindow({
  label,
  w,
  threshold,
  stale,
}: {
  label: string
  w: LlmLimitWindow | null
  threshold?: number | null
  stale?: boolean
}) {
  const used = w?.used_percent
  const hasUsed = typeof used === 'number' && Number.isFinite(used)
  const pct = hasUsed ? Math.max(0, Math.min(100, used)) : 0
  const thr = typeof threshold === 'number' ? Math.max(0, Math.min(100, threshold)) : null
  const tone = !hasUsed || thr == null ? '' : used >= thr ? 'danger' : used >= thr - 10 ? 'warn' : ''
  const outdated = !!(stale || w?.stale)
  return (
    <div className="meter">
      <div className="meter-top">
        <span className="meter-kind usage-label">{label}</span>
        <span className="meter-val">{hasUsed ? <strong>{Math.round(used)}%</strong> : <span className="hint">—</span>}</span>
      </div>
      <div className="usage-track">
        <div
          className="bar"
          role="progressbar"
          aria-label={`${label} usage`}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={hasUsed ? Math.round(used) : undefined}
        >
          <div className={cx('bar-fill', tone)} style={{ width: `${pct}%` }} />
        </div>
        {thr != null && <span className="usage-marker" style={{ left: `${thr}%` }} aria-hidden="true" />}
      </div>
      <p className="hint usage-meta">
        {thr != null && <span>Agent pauses above {thr}%</span>}
        {w?.resets_at != null && <span>{formatReset(w.resets_at)}</span>}
        {outdated && <span className="usage-stale">may be outdated</span>}
      </p>
    </div>
  )
}

function Meter({ kind, c }: { kind: string; c: Counter }) {
  const pct = c.cap_today ? Math.min(100, (c.today / c.cap_today) * 100) : 0
  const full = !!c.cap_today && c.today >= c.cap_today
  const label = `${kind}s today`
  return (
    <div className="meter">
      <div className="meter-top">
        <span className="meter-kind">
          {kindIcon(kind)} {kind}s today
        </span>
        <span className="meter-val">
          <strong>{c.today}</strong>
          {c.cap_today != null && <> / {c.cap_today}</>}
        </span>
      </div>
      <div
        className="bar"
        role="progressbar"
        aria-label={label}
        aria-valuemin={0}
        aria-valuemax={c.cap_today ?? undefined}
        aria-valuenow={c.today}
      >
        <div className={cx('bar-fill', full && 'full')} style={{ width: `${pct}%` }} />
      </div>
      {c.cap_week != null && (
        <p className="hint">
          This week {c.week} / {c.cap_week}
        </p>
      )}
    </div>
  )
}

function Ext({ href, children }: { href: string | null; children: ReactNode }) {
  return href ? (
    <a href={href} target="_blank" rel="noopener noreferrer">
      {children}
    </a>
  ) : (
    <>{children}</>
  )
}

function ActionRow({ a }: { a: Action }) {
  const p = a.payload ?? {}
  let body: ReactNode
  if (a.kind === 'comment') {
    body = (
      <>
        <p className="plain">“{truncate(str(p.text), 180)}”</p>
        {safeUrl(p.post_url) && (
          <p>
            <Ext href={safeUrl(p.post_url)}>View post</Ext>
          </p>
        )}
      </>
    )
  } else if (a.kind === 'connect') {
    const u = str(p.linkedin_username)
    body = (
      <>
        <p>
          <Ext href={u ? `https://www.linkedin.com/in/${encodeURIComponent(u)}/` : null}>{u ? `@${u}` : 'Unknown profile'}</Ext>
        </p>
        {str(p.note) && <p className="plain">“{truncate(str(p.note), 160)}”</p>}
      </>
    )
  } else if (a.kind === 'post') {
    body = (
      <>
        <p className="plain">{truncate(str(p.text), 180)}</p>
        {safeUrl(a.result.url) && (
          <p>
            <Ext href={safeUrl(a.result.url)}>View post</Ext>
          </p>
        )}
      </>
    )
  } else {
    body = <p className="plain">{truncate(JSON.stringify(p), 160)}</p>
  }

  return (
    <li className="action">
      <span className={cx('kind-icon', `kind-${a.kind}`)} title={a.kind}>
        {kindIcon(a.kind)}
      </span>
      <div className="action-main">
        <div className="action-top">
          <strong className="action-kind">{a.kind}</strong>
          <Pill tone={a.status}>{a.status}</Pill>
          {a.result?.dry_run === true && <Pill tone="muted">dry run</Pill>}
          <time className="hint" dateTime={a.created_at}>
            {timeAgo(a.executed_at ?? a.created_at)}
          </time>
        </div>
        {body}
        {a.reason && <p className="hint reason">{a.reason}</p>}
        {a.error && <p className="form-error">{a.error}</p>}
      </div>
    </li>
  )
}
