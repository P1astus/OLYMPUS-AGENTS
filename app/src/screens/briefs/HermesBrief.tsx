import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { api, type Brief, type BriefSource, type Quote, type QuoteSnapshot } from '../../api'
import { records, asArray, domain, fmtMoney, fmtPct, isRecord, pctTone } from '../../briefUtil'
import { CloseIcon } from '../../components/Icons'
import { ErrorNote, Loading } from '../../components/Bits'
import { useBriefs } from '../../hooks/useBriefs'
import { cx, hhmm, safeUrl, str } from '../../util'

interface Story {
  headline?: string
  ticker?: string
  text?: string
  label?: string
  sources?: BriefSource[]
}
interface Filing {
  ticker?: string
  form?: string
  date?: string
  url?: string
}

const FUTURES: Array<[string, string]> = [
  ['NQ=F', 'Nasdaq-100'],
  ['ES=F', 'S&P 500'],
  ['^STOXX50E', 'Euro Stoxx 50'],
]

const SECTIONS: Array<[string, string]> = [
  ['your_stocks', 'Your stocks'],
  ['macro', 'Macro'],
  ['ai', 'AI'],
  ['big_news', 'Big news'],
]

function Pct({ v, className }: { v: number | null | undefined; className?: string }) {
  return <span className={cx('num pct', `pct-${pctTone(v)}`, className)}>{fmtPct(v)}</span>
}

function shortDate(iso: string | undefined): string {
  if (!iso) return ''
  const d = new Date(`${iso}T12:00:00`)
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short' })
}

function StoryItem({ s }: { s: Story }) {
  const title = str(s.headline) || str(s.ticker)
  const label = s.label === 'likely' ? 'likely' : s.label === 'reported' ? 'reported' : ''
  const seen = new Set<string>()
  const links = asArray<BriefSource>(s.sources).flatMap((src) => {
    const url = safeUrl(src?.url)
    const d = domain(url)
    if (!url || !d || seen.has(d)) return []
    seen.add(d)
    return [{ url, d, title: str(src.title) }]
  })
  return (
    <li className="story">
      <div className="story-head">
        {title && <b className="story-title">{title}</b>}
        {label && (
          <span className={cx('tag', label === 'likely' && 'tag-likely')} title={label === 'likely' ? 'An inference, not a reported fact' : 'Stated by a source'}>
            {label}
          </span>
        )}
      </div>
      {s.text && <p className="story-text">{s.text}</p>}
      {links.length > 0 && (
        <p className="story-src">
          {links.slice(0, 3).map((l, i) => (
            <span key={l.d}>
              {i > 0 && ' · '}
              <a href={l.url} target="_blank" rel="noopener noreferrer" title={l.title || undefined}>
                {l.d}
              </a>
            </span>
          ))}
        </p>
      )}
    </li>
  )
}

/** Futures strip: three index futures, name and signed percent. */
function Futures({ rows }: { rows: Quote[] }) {
  return (
    <div className="futures" role="list" aria-label="Index futures">
      {FUTURES.map(([ticker, label]) => {
        const q = rows.find((r) => r.ticker === ticker)
        return (
          <div key={ticker} className="fut" role="listitem">
            <span className="fut-name">{label}</span>
            <Pct v={q?.change_pct} />
          </div>
        )
      })}
    </div>
  )
}

function Watchlist({
  rows,
  hasPre,
  onRemove,
  onAdd,
  loading,
}: {
  rows: Quote[]
  hasPre: boolean
  onRemove: (t: string) => void
  onAdd: (t: string) => Promise<string | null>
  loading: boolean
}) {
  const [draft, setDraft] = useState('')
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const submit = async (e: FormEvent) => {
    e.preventDefault()
    const t = draft.trim().toUpperCase()
    if (!t || busy) return
    setBusy(true)
    setErr(null)
    const problem = await onAdd(t)
    setBusy(false)
    if (problem) setErr(problem)
    else setDraft('')
  }
  return (
    <div className={cx('wl', hasPre && 'has-pre')}>
      {rows.length === 0 ? (
        <p className="empty-line">{loading ? 'Loading your watchlist…' : 'Your watchlist is empty. Add a ticker below.'}</p>
      ) : (
        <div className="wl-table" role="table" aria-label="Watchlist">
          <div className="wl-row wl-head" role="row">
            <span role="columnheader">Ticker</span>
            <span role="columnheader" className="r">Last</span>
            <span role="columnheader" className="r">Day</span>
            {hasPre && (
              <span role="columnheader" className="r wl-pre" title="Pre-market change">
                Pre-mkt
              </span>
            )}
            <span aria-hidden="true" />
          </div>
          {rows.map((q) => (
            <div key={q.ticker} className="wl-row" role="row">
              <span role="cell" className="wl-id">
                <b>{q.ticker}</b>
                {q.name && <span className="wl-name">{q.name}</span>}
              </span>
              <span role="cell" className="r num wl-last">
                {fmtMoney(q.last)}
              </span>
              <span role="cell" className="r">
                <Pct v={q.change_pct} />
              </span>
              {hasPre && (
                <span role="cell" className="r wl-pre">
                  <Pct v={q.pre_market_change_pct} />
                </span>
              )}
              <span role="cell" className="r">
                <button type="button" className="wl-x" aria-label={`Remove ${q.ticker}`} onClick={() => onRemove(q.ticker)}>
                  <CloseIcon />
                </button>
              </span>
            </div>
          ))}
        </div>
      )}
      <form className="wl-add" onSubmit={(e) => void submit(e)} noValidate>
        <input
          className="input wl-input"
          value={draft}
          onChange={(e) => {
            setDraft(e.target.value.toUpperCase())
            if (err) setErr(null)
          }}
          placeholder="Add ticker"
          aria-label="Add ticker"
          aria-invalid={err ? true : undefined}
          aria-describedby={err ? 'wl-err' : undefined}
          autoCapitalize="characters"
          autoCorrect="off"
          autoComplete="off"
          spellCheck={false}
          enterKeyHint="done"
          maxLength={16}
          disabled={busy}
        />
        <button type="submit" className="btn" disabled={busy || !draft.trim()}>
          {busy ? 'Adding…' : 'Add'}
        </button>
      </form>
      {err && (
        <p id="wl-err" className="form-error" role="alert">
          {err}
        </p>
      )}
    </div>
  )
}

export function HermesBrief() {
  const { briefs, error, reload } = useBriefs('hermes', 5, { markRead: true })
  const brief: Brief | undefined = briefs?.find((b) => b.kind === 'daily') ?? briefs?.[0]
  const data = isRecord(brief?.data) ? brief.data : {}
  const snap = (isRecord(data.snapshot) ? data.snapshot : {}) as QuoteSnapshot

  const [live, setLive] = useState<QuoteSnapshot | null>(null)
  const [liveState, setLiveState] = useState<'loading' | 'ok' | 'error'>('loading')
  const [removed, setRemoved] = useState<{ ticker: string; index: number } | null>(null)
  const [hidden, setHidden] = useState<Set<string>>(new Set())
  const chain = useRef<Promise<unknown>>(Promise.resolve())
  const undoTimer = useRef<number | undefined>(undefined)

  const loadQuotes = useCallback(async () => {
    try {
      const q = await api.hermesQuotes()
      setLive(q)
      setLiveState('ok')
      setHidden(new Set())
    } catch (e) {
      if ((e as { status?: number }).status !== 401) setLiveState('error')
    }
  }, [])
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void loadQuotes()
    const onVisible = () => document.visibilityState === 'visible' && void loadQuotes()
    document.addEventListener('visibilitychange', onVisible)
    return () => {
      document.removeEventListener('visibilitychange', onVisible)
      window.clearTimeout(undoTimer.current)
    }
  }, [loadQuotes])

  const futures = asArray<Quote>(live?.futures).length ? asArray<Quote>(live?.futures) : asArray<Quote>(snap.futures)
  const source = asArray<Quote>(live?.watchlist).length || liveState === 'ok' ? asArray<Quote>(live?.watchlist) : asArray<Quote>(snap.watchlist)
  const rows = source.filter((q) => q && q.ticker && !hidden.has(q.ticker))
  const hasPre = rows.some((q) => typeof q.pre_market_change_pct === 'number')
  const asOf = live?.as_of ?? snap.as_of

  /** Read the saved settings, change only the watchlist, write the whole object back. One at a time. */
  const saveWatchlist = useCallback((fn: (list: string[]) => string[]) => {
    const run = async () => {
      const cur = await api.getSettings('hermes')
      const list = asArray<string>(cur.data?.watchlist).filter((t) => typeof t === 'string')
      await api.putSettings('hermes', { ...cur.data, watchlist: fn(list) })
    }
    const next = chain.current.then(run, run)
    chain.current = next.catch(() => undefined)
    return next
  }, [])

  const onRemove = (ticker: string) => {
    const index = rows.findIndex((r) => r.ticker === ticker)
    setHidden((h) => new Set(h).add(ticker))
    setRemoved({ ticker, index })
    window.clearTimeout(undoTimer.current)
    undoTimer.current = window.setTimeout(() => setRemoved(null), 8000)
    saveWatchlist((l) => l.filter((t) => t !== ticker)).catch(() => {
      setHidden((h) => {
        const n = new Set(h)
        n.delete(ticker)
        return n
      })
      setRemoved(null)
      setLiveState('error')
    })
  }
  const onUndo = () => {
    if (!removed) return
    const { ticker, index } = removed
    setRemoved(null)
    window.clearTimeout(undoTimer.current)
    setHidden((h) => {
      const n = new Set(h)
      n.delete(ticker)
      return n
    })
    saveWatchlist((l) => (l.includes(ticker) ? l : [...l.slice(0, Math.max(0, index)), ticker, ...l.slice(Math.max(0, index))]))
      .then(() => loadQuotes())
      .catch(() => void loadQuotes())
  }
  const onAdd = async (ticker: string): Promise<string | null> => {
    try {
      await saveWatchlist((l) => (l.includes(ticker) ? l : [...l, ticker]))
      await loadQuotes()
      return null
    } catch (e) {
      const status = (e as { status?: number }).status
      if (status === 401) return null
      return status && status >= 400 && status < 500 ? (e as Error).message : 'Could not save. Check your connection and try again.'
    }
  }

  const stories = SECTIONS.map(([key, label]) => ({ key, label, items: records<Story>(data[key]) }))
  const anyStory = stories.some((s) => s.items.length > 0)
  const earnings = records<{ ticker?: string; date?: string }>(snap.earnings)
  const filings = records<Filing>(snap.filings as unknown)

  return (
    <div className="body brief-view">
      {brief ? (
        <p className="brief-meta">
          {str(brief.title) || 'Brief'} · <span className="num">{hhmm(brief.created_at)}</span>
        </p>
      ) : briefs ? (
        <p className="brief-meta">No brief yet</p>
      ) : null}
      {error && !briefs && <ErrorNote message={error} onRetry={() => void reload()} />}
      {!briefs && !error && <Loading />}

      <Futures rows={futures} />

      <h2 className="sec">
        <span>Watchlist</span>
        <span className="sec-meta">
          {liveState === 'loading' && !live ? 'Refreshing…' : liveState === 'error' ? 'Live prices unavailable' : asOf ? <>As of <span className="num">{hhmm(asOf)}</span></> : ''}
        </span>
      </h2>
      <Watchlist rows={rows} hasPre={hasPre} loading={liveState === 'loading'} onRemove={onRemove} onAdd={onAdd} />
      {removed && (
        <p className="undo" role="status">
          <span>Removed {removed.ticker}</span>
          <button type="button" className="linkish" onClick={onUndo}>
            Undo
          </button>
        </p>
      )}

      {stories.map(
        (s) =>
          s.items.length > 0 && (
            <section key={s.key}>
              <h2 className="sec">
                <span>{s.label}</span>
              </h2>
              <ul className="stories">
                {s.items.map((it, i) => (
                  <StoryItem key={i} s={it} />
                ))}
              </ul>
            </section>
          ),
      )}
      {brief && !anyStory && <p className="empty-line">No stories in this brief.</p>}

      {earnings.length > 0 && (
        <section>
          <h2 className="sec">
            <span>Earnings</span>
          </h2>
          <ul className="mini">
            {earnings.map((e, i) => (
              <li key={i}>
                <b>{str(e.ticker)}</b>
                <span className="num">{shortDate(e.date)}</span>
              </li>
            ))}
          </ul>
        </section>
      )}
      {filings.length > 0 && (
        <section>
          <h2 className="sec">
            <span>Filings</span>
          </h2>
          <ul className="mini">
            {filings.map((f, i) => {
              const url = safeUrl(f.url)
              const inner = (
                <>
                  <b>{str(f.ticker)}</b>
                  <span className="mini-form">{str(f.form)}</span>
                  <span className="num">{shortDate(f.date)}</span>
                </>
              )
              return <li key={i}>{url ? <a href={url} target="_blank" rel="noopener noreferrer">{inner}</a> : inner}</li>
            })}
          </ul>
        </section>
      )}
    </div>
  )
}
