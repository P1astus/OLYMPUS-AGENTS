import { useEffect, useState, type ReactNode } from 'react'
import { api, authedFetch, type Approval, type CodeMergeFile, type CodeMergePayload, type OpportunityOutcome } from '../api'
import { domain, isRecord, records } from '../briefUtil'
import { euros, fieldRows, finite, label, outcomeLabel, OUTCOMES, plainValue, type Row } from '../odysseusUtil'
import { useHub } from '../context/Hub'
import { safeUrl, str } from '../util'
import { Spinner } from './Bits'
import '../odysseus.css'

/* Approval cards for Odysseus (opportunity, spend_proposal, test_plan) and a safe generic card for any other kind. */

export type CardProps = {
  approval: Approval
  onUpdated: (a: Approval) => void
  onSettled: (msg: string, id: number) => void
  /** Opportunity only: the owner confirmed they sent it. The parent may keep the card on screen. */
  onSent?: (a: Approval) => void
}

/* ---------- small formatters ---------- */

function Num({ children }: { children: ReactNode }) {
  return <span className="num">{children}</span>
}

function joinDot(parts: ReactNode[]): ReactNode {
  const shown = parts.filter(Boolean)
  return shown.map((p, i) => (
    <span key={i}>
      {i > 0 && <span className="opp-sep"> · </span>}
      {p}
    </span>
  ))
}

function useDecide(approval: Approval) {
  const { toast } = useHub()
  const [busy, setBusy] = useState<string | null>(null)
  const run = async (kind: string, fn: () => Promise<void>) => {
    setBusy(kind)
    try {
      await fn()
    } catch (e) {
      if ((e as { status?: number }).status !== 401) toast((e as Error).message, 'error')
    } finally {
      setBusy(null)
    }
  }
  return { busy, run, id: approval.id }
}


/* ---------- Website cards: demo preview ---------- */

/** Demo URLs are hub-relative. Anything else is ignored. */
function demoPath(v: unknown): string | null {
  const u = str(v)
  return /^\/api\/odysseus\/demos\/[^\s?#]*$/.test(u) ? u : null
}

/** An <img> can't send the bearer header, so the screenshot is fetched with auth and shown from an object URL. */
function useAuthedImage(path: string | null): { src: string | null; failed: boolean } {
  const [state, setState] = useState<{ path: string | null; src: string | null; failed: boolean }>({ path: null, src: null, failed: false })
  useEffect(() => {
    if (!path) return
    const ac = new AbortController()
    let url: string | null = null
    authedFetch(path, ac.signal)
      .then((r) => r.blob())
      .then((b) => {
        url = URL.createObjectURL(b)
        setState({ path, src: url, failed: false })
      })
      .catch((e) => {
        if ((e as Error).name !== 'AbortError') setState({ path, src: null, failed: true })
      })
    return () => {
      ac.abort()
      if (url) URL.revokeObjectURL(url)
    }
  }, [path])
  if (!path) return { src: null, failed: false }
  return state.path === path ? { src: state.src, failed: state.failed } : { src: null, failed: false }
}

function DemoPreview({ screenshot, preview, pages }: { screenshot: string | null; preview: string | null; pages: string[] }) {
  const { toast } = useHub()
  const { src, failed } = useAuthedImage(screenshot)
  const [opening, setOpening] = useState(false)

  const open = async () => {
    if (!preview || opening) return
    // The tab must open inside the tap, or iOS blocks it. Fill it once the authed fetch returns.
    const tab = window.open('', '_blank')
    setOpening(true)
    try {
      const r = await authedFetch(preview)
      const html = await r.text()
      // The demo runs inside a sandboxed frame (opaque origin) so its scripts can never read the app's stored passcode.
      const esc = html.replace(/&/g, '&amp;').replace(/"/g, '&quot;')
      const page = `<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Demo</title><style>html,body{margin:0;height:100%;background:#fff}iframe{border:0;width:100%;height:100%}</style><iframe sandbox="allow-scripts allow-forms allow-popups" srcdoc="${esc}"></iframe>`
      const url = URL.createObjectURL(new Blob([page], { type: 'text/html' }))
      if (tab) tab.location.href = url
      else window.location.href = url
      window.setTimeout(() => URL.revokeObjectURL(url), 60000)
    } catch (e) {
      tab?.close()
      if ((e as { status?: number }).status !== 401) toast('Could not open the demo.', 'error')
    } finally {
      setOpening(false)
    }
  }

  if (!screenshot && !preview) return null
  return (
    <section className="opp-demo" aria-label="Demo website">
      <div className="opp-demo-top">
        <span className="opp-k">Demo · only on your Mac</span>
        {pages.length > 0 && <span className="opp-demo-pages">{pages.slice(0, 5).join(' · ')}</span>}
      </div>
      {screenshot && (
        <div className={src ? 'opp-demo-shot' : failed ? 'opp-demo-shot opp-demo-off' : 'opp-demo-shot opp-demo-wait'}>
          {src ? <img src={src} alt="Screenshot of the demo website" decoding="async" /> : <span>{failed ? 'Preview unavailable' : ''}</span>}
        </div>
      )}
      {preview && (
        <button type="button" className="btn opp-demo-open" disabled={opening} onClick={() => void open()}>
          {opening && <Spinner label="Opening" />}
          Open demo
        </button>
      )}
    </section>
  )
}

const GAP_LABEL: Record<string, string> = { none: 'No website', dead: 'Website is down', outdated: 'Website is outdated' }

function sinceLabel(iso: string): string {
  const t = Date.parse(iso)
  if (!Number.isFinite(t)) return ''
  const days = (Date.now() - t) / 86400000
  if (days <= 31) return 'active this month'
  return `last post ${new Date(t).toLocaleDateString('en-GB', { month: 'short', year: 'numeric' })}`
}

/* ---------- Opportunity ---------- */

export function OutcomePicker({
  opportunityId,
  outcomes,
  onRecorded,
}: {
  opportunityId: number
  outcomes: string[]
  onRecorded?: () => void
}) {
  const { toast } = useHub()
  const [done, setDone] = useState<string[]>(outcomes)
  const [busy, setBusy] = useState<string | null>(null)
  const [askAmount, setAskAmount] = useState(false)
  const [amount, setAmount] = useState('')

  const parsed = Number(amount.replace(',', '.'))
  const amountOk = Number.isFinite(parsed) && parsed > 0

  const record = async (outcome: OpportunityOutcome, amount_eur?: number) => {
    setBusy(outcome)
    try {
      const r = await api.opportunityOutcome(opportunityId, amount_eur === undefined ? { outcome } : { outcome, amount_eur })
      setDone((d) => (d.includes(outcome) ? d : [...d, outcome]))
      setAskAmount(false)
      setAmount('')
      const extra = [
        typeof r?.income_recorded === 'number' && r.income_recorded > 0 ? `€${r.income_recorded.toLocaleString('en-GB', { maximumFractionDigits: 2 })} recorded` : '',
        r?.milestone ? `Milestone: ${r.milestone.replace(/_/g, ' ')}` : '',
      ].filter(Boolean)
      toast(extra.length ? extra.join(' · ') : `Marked ${outcomeLabel(outcome).toLowerCase()}.`)
      onRecorded?.()
    } catch (e) {
      if ((e as { status?: number }).status !== 401) toast((e as Error).message, 'error')
    } finally {
      setBusy(null)
    }
  }

  return (
    <div className="opp-outcomes">
      <div className="opp-chips" role="group" aria-label="Outcome">
        {OUTCOMES.map((o) => (
          <button
            key={o.id}
            type="button"
            className="ochip"
            aria-pressed={done.includes(o.id)}
            disabled={busy !== null}
            onClick={() => (o.id === 'paid' ? setAskAmount((v) => !v) : void record(o.id))}
          >
            {busy === o.id && <Spinner label="Saving" />}
            {o.label}
          </button>
        ))}
      </div>
      {askAmount && (
        <form
          className="opp-amount"
          onSubmit={(e) => {
            e.preventDefault()
            if (amountOk) void record('paid', parsed)
          }}
        >
          <label className="opp-label" htmlFor={`amt${opportunityId}`}>
            How much did they pay?
          </label>
          <div className="opp-amount-row">
            <span className="num opp-cur" aria-hidden="true">
              €
            </span>
            <input
              id={`amt${opportunityId}`}
              className="input input-num"
              inputMode="decimal"
              autoComplete="off"
              spellCheck={false}
              name="amount"
              enterKeyHint="done"
              placeholder="400"
              value={amount}
              onChange={(e) => setAmount(e.target.value)}
            />
            <button type="submit" className="btn btn-primary" disabled={!amountOk || busy !== null}>
              Record
            </button>
          </div>
        </form>
      )}
    </div>
  )
}

function mailtoFor(payload: Record<string, unknown>, contact: Record<string, unknown>, draft: Record<string, unknown>): string | null {
  const given = str(payload.mailto)
  if (/^mailto:/i.test(given)) return given
  const addr = str(contact.value)
  if (contact.type === 'email' && /^[^\s@]+@[^\s@]+$/.test(addr)) {
    return `mailto:${addr}?subject=${encodeURIComponent(str(draft.subject))}&body=${encodeURIComponent(str(draft.body))}`
  }
  return null
}

type Step = 'idle' | 'opened' | 'edit' | 'reject'

export function OpportunityCard({ approval, onUpdated, onSettled, onSent }: CardProps) {
  const { toast } = useHub()
  const { busy, run } = useDecide(approval)
  const p = approval.payload
  const biz = isRecord(p.business) ? p.business : {}
  const contact = isRecord(biz.contact) ? biz.contact : {}
  const offer = isRecord(p.offer) ? p.offer : {}
  const earn = isRecord(p.earnings) ? p.earnings : {}
  const draft = isRecord(p.draft) ? p.draft : {}
  const evidence = records<Record<string, unknown>>(p.evidence)
  const plan = records<Record<string, unknown>>(p.plan)
  const opportunityId = finite(p.opportunity_id)

  const dp = isRecord(p.depth) ? p.depth : null
  const dpCritic = dp && isRecord(dp.critic) ? dp.critic : null
  const depth = dp
    ? {
        mode: str(dp.mode),
        read: finite(dp.sources_read_about_company),
        checked: !!dpCritic,
        notes: Array.isArray(dpCritic?.notes) ? (dpCritic.notes as unknown[]).map((n) => str(n)).filter(Boolean) : [],
      }
    : null
  const strList = (v: unknown): string[] => (Array.isArray(v) ? v.map((x) => str(x)).filter(Boolean) : [])
  const about = str(biz.profile) || str(biz.about)
  const aboutSources = records<Record<string, unknown>>(biz.about_sources)
    .map((s) => ({ title: str(s.title), url: safeUrl(s.url) }))
    .filter((s): s is { title: string; url: string } => !!s.url)
    .slice(0, 4)
  const siteUrl = safeUrl(biz.website)
  const oneLiner = str(offer.one_liner)
  const howItWorks = str(offer.how_it_works)
  const offerWhat = str(offer.what)
  const whatWeBuild = strList(offer.what_we_build).length ? strList(offer.what_we_build) : strList(offer.capabilities)
  const whatTheyGive = strList(offer.what_they_give)
  const setupDays = finite(offer.setup_days)
  const risks = strList(p.risks)
  const beforeAfter = isRecord(offer.before_after) ? offer.before_after : {}
  const baToday = str(beforeAfter.today)
  const baWith = str(beforeAfter.with_us)
  const stepsDetailed = records<Record<string, unknown>>(offer.steps_detailed).filter((s) => str(s.title) || str(s.what_happens))
  const pay = isRecord(offer.payment) ? offer.payment : {}
  const paySetup = finite(pay.setup_fee_eur)
  const payMonthly = finite(pay.monthly_eur)
  const payGet = str(pay.what_they_get)
  const pain = isRecord(p.pain) ? p.pain : {}
  const painTask = str(pain.task)
  const painToday = finite(pain.hours_per_week_today)
  const painWith = finite(pain.hours_per_week_with_us)
  const painValue = finite(pain.value_eur_per_month)
  const painLost = finite(pain.lost_revenue_eur_per_month)
  const painEvidence = records<Record<string, unknown>>(pain.evidence)
    .map((e) => ({ title: str(e.source_title) || str(e.claim), url: safeUrl(e.source_url) }))
    .filter((e): e is { title: string; url: string } => !!e.url)
    .slice(0, 4)
  const isWebsite = str(p.kind) === 'website'
  const demo = isRecord(p.demo) ? p.demo : null
  const demoShot = demo ? demoPath(demo.screenshot_url) : null
  const demoPreview = demo ? demoPath(demo.preview_url) : null
  const demoPages = demo ? strList(demo.pages) : []
  const gapRec = isRecord(p.website_gap) ? p.website_gap : null
  const gapStatus = gapRec ? str(gapRec.status) : ''
  const gapLabel = GAP_LABEL[gapStatus] ?? ''
  const gapHost = gapRec ? domain(gapRec.checked_url) : ''
  const links = (v: unknown) =>
    records<Record<string, unknown>>(v)
      .map((e) => ({ title: str(e.source_title) || str(e.claim) || str(e.platform), url: safeUrl(e.source_url) ?? safeUrl(e.url) }))
      .filter((e): e is { title: string; url: string } => !!e.url)
      .slice(0, 4)
  const gapEvidence = gapRec ? links(gapRec.evidence) : []
  const gapClaims = gapRec ? records<Record<string, unknown>>(gapRec.evidence).map((e) => str(e.claim)).filter(Boolean).slice(0, 3) : []
  const dem = isRecord(p.demand) ? p.demand : null
  const reviews = dem ? finite(dem.reviews) : null
  const reviewSrc = dem ? str(dem.review_source) : ''
  const socials = dem
    ? records<Record<string, unknown>>(dem.social)
        .map((s2) => ({
          name: str(s2.platform).replace(/^./, (c) => c.toUpperCase()),
          url: safeUrl(s2.url),
          since: str(s2.last_post_at) ? sinceLabel(str(s2.last_post_at)) : '',
        }))
        .filter((s2) => s2.name)
        .slice(0, 4)
    : []
  const addon = isRecord(offer.addon) ? offer.addon : null
  const addonName = addon ? str(addon.name) : ''
  const addonMonthly = addon ? finite(addon.monthly_eur) : null
  const addonLine = addon ? str(addon.one_liner) : ''
  const hasGap = !!gapLabel || gapEvidence.length > 0 || reviews !== null || socials.length > 0
  const hasPain = !isWebsite && (painToday !== null || painValue !== null || !!painTask)
  const shareOfValue = finite(pay.share_of_value)
  const sharePct = shareOfValue === null ? null : Math.round(shareOfValue > 1 ? shareOfValue : shareOfValue * 100)
  const terms = records<Record<string, unknown>>(offer.terms).filter((t) => str(t.term) && str(t.meaning))

  const isForm = draft.channel === 'form' || contact.type === 'form'
  const formUrl = safeUrl(contact.value)
  const mailto = isForm ? null : mailtoFor(p, contact, draft)
  const subject = str(draft.subject)
  const body = str(draft.body)
  const lang = str(draft.language).toLowerCase()
  const tr = isRecord(draft.translation_en) ? draft.translation_en : null
  const trSubject = tr ? str(tr.subject) : ''
  const trBody = tr ? str(tr.body) : ''
  const hasTr = !!(trSubject || trBody)
  const langName = lang === 'nl' ? 'Dutch' : lang === 'pl' ? 'Polish' : lang === 'en' ? 'English' : lang ? lang.toUpperCase() : ''

  const [step, setStep] = useState<Step>('idle')
  const [sent, setSent] = useState(approval.status !== 'pending')
  const [instruction, setInstruction] = useState('')
  const [reason, setReason] = useState('')
  const [copied, setCopied] = useState(false)
  const [showOriginal, setShowOriginal] = useState(false)
  const [allSteps, setAllSteps] = useState(false)

  const name = str(biz.name) || approval.title || 'Unnamed business'
  const place = [str(biz.city), str(biz.country)].filter(Boolean).join(', ')
  const where = [place, str(biz.sector)].filter(Boolean).join(' · ')
  const evShown = finite(earn.expected_value_eur_12m)
  const setup = finite(earn.setup_fee_eur)
  const monthly = finite(earn.monthly_eur)
  const prob = finite(earn.probability)
  const hours = finite(earn.owner_hours_total)
  const perHour = finite(earn.expected_profit_per_owner_hour_eur)
  // Owner (2026-11-30): show what a "yes" is worth first; the probability-weighted value is only for ranking.
  const yearIfYes = setup !== null || monthly !== null ? (setup ?? 0) + 12 * (monthly ?? 0) : null
  const perHourIfYes = yearIfYes !== null && hours ? yearIfYes / hours : null
  const oneOff = paySetup ?? setup
  const recurring = payMonthly ?? monthly
  const chancePct = prob === null ? null : Math.round(prob > 1 ? prob : prob * 100)

  const price =
    setup !== null && monthly !== null ? (
      <>
        <Num>{euros(setup)}</Num> setup + <Num>{euros(monthly)}</Num>/mo
      </>
    ) : setup !== null ? (
      <>
        <Num>{euros(setup)}</Num> setup
      </>
    ) : monthly !== null ? (
      <>
        <Num>{euros(monthly)}</Num>/mo
      </>
    ) : null
  const chanceNote =
    str(earn.chance_source) === 'calibrated' && finite(earn.calibration_n) !== null
      ? `based on ${finite(earn.calibration_n)} sent card${finite(earn.calibration_n) === 1 ? '' : 's'}`
      : 'estimate'
  const chance =
    prob === null ? null : (
      <>
        <Num>{Math.round(prob > 1 ? prob : prob * 100)}%</Num> chance ({chanceNote})
      </>
    )
  const time =
    hours === null ? null : (
      <>
        <Num>{+hours.toFixed(1)}</Num> h of your time
      </>
    )
  const rate =
    perHour === null ? null : (
      <Num>
        {euros(perHour)}/h
      </Num>
    )

  const openChannel = () => {
    if (isForm && formUrl) window.open(formUrl, '_blank', 'noopener,noreferrer')
    else if (mailto) window.location.href = mailto
    setStep('opened')
  }

  const copy = async () => {
    const text = [subject, body].filter(Boolean).join('\n\n')
    try {
      await navigator.clipboard.writeText(text)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1600)
    } catch {
      toast('Could not copy. Select the text instead.', 'error')
    }
  }

  const confirmSent = () =>
    void run('approve', async () => {
      const r = await api.decide(approval.id, { decision: 'approve' })
      setSent(true)
      setStep('idle')
      onSent?.({ ...approval, ...r, payload: isRecord(r?.payload) && Object.keys(r.payload).length ? r.payload : approval.payload })
    })
  const edit = () =>
    void run('edit', async () => {
      const r = await api.decide(approval.id, { decision: 'edit', instruction: instruction.trim() })
      setInstruction('')
      setStep('idle')
      onUpdated(r)
      toast('Draft rewritten.')
    })
  const reject = () =>
    void run('reject', async () => {
      await api.decide(approval.id, {
        decision: 'reject',
        ...(reason.trim() ? { payload: { reason: reason.trim() } } : {}),
      })
      onSettled('Declined.', approval.id)
    })

  const disabled = busy !== null

  return (
    <article className="card opp" aria-label={name}>
      <header className="opp-head">
        <h2 className="opp-name">{name}</h2>
        {where && <p className="opp-where">{where}</p>}
        {siteUrl && (
          <a href={siteUrl} target="_blank" rel="noopener noreferrer" className="opp-site">
            {domain(siteUrl) || siteUrl}
          </a>
        )}
        {!oneLiner && str(offer.name) && <p className="opp-offer">{str(offer.name)}</p>}
      </header>

      {isWebsite && demo && <DemoPreview screenshot={demoShot} preview={demoPreview} pages={demoPages} />}

      {isWebsite && hasGap && (
        <section className="opp-sec opp-gap" aria-label="Why they need a website">
          <h3 className="opp-h">Why they need a site</h3>
          {gapLabel && (
            <p className="opp-pain-h">
              {gapLabel}
              {gapHost && gapStatus !== 'none' && <span className="opp-gap-host"> · {gapHost}</span>}
            </p>
          )}
          {gapClaims.length > 0 && (
            <ul className="opp-bullets">
              {gapClaims.map((t, i) => (
                <li key={i}>{t}</li>
              ))}
            </ul>
          )}
          {gapEvidence.length > 0 && (
            <p className="opp-srcs">
              {gapEvidence.map((e, i) => (
                <a key={i} href={e.url} target="_blank" rel="noopener noreferrer" className="opp-src">
                  {domain(e.url) || e.title || 'Source'}
                </a>
              ))}
            </p>
          )}
          {(reviews !== null || socials.length > 0) && (
            <p className="opp-pain-v opp-demand">
              {joinDot([
                reviews !== null ? (
                  <>
                    <Num>{reviews.toLocaleString('en-GB')}</Num> {reviewSrc ? `${reviewSrc} ` : ''}
                    {reviews === 1 ? 'review' : 'reviews'}
                  </>
                ) : null,
                ...socials.map((s2) => {
                  const t = [s2.name, s2.since].filter(Boolean).join(' ')
                  return s2.url ? (
                    <a key={s2.name} href={s2.url} target="_blank" rel="noopener noreferrer" className="opp-src opp-src-inline">
                      {t}
                    </a>
                  ) : (
                    t
                  )
                }),
              ])}
            </p>
          )}
        </section>
      )}

      {depth && (
        <div className="opp-depth">
          <p>
            <b>{depth.mode === 'deep' ? 'Deep research' : 'Normal research'}</b>
            {depth.read !== null && depth.read > 0 && (
              <>
                {' · '}
                <span className="num">{depth.read}</span> {depth.read === 1 ? 'page' : 'pages'} read about this company
              </>
            )}
            {depth.checked && ' · checked by critic'}
          </p>
          {depth.notes.length > 0 && (
            <details>
              <summary>Critic notes</summary>
              <ul>
                {depth.notes.map((n, i) => (
                  <li key={i}>{n}</li>
                ))}
              </ul>
            </details>
          )}
        </div>
      )}

      {about && (
        <section className="opp-sec" aria-label="About the company">
          <h3 className="opp-h">About the company</h3>
          <p className="opp-para">{about}</p>
          {aboutSources.length > 0 && (
            <p className="opp-srcs">
              {aboutSources.map((s, i) => (
                <a key={i} href={s.url} target="_blank" rel="noopener noreferrer" className="opp-src">
                  {domain(s.url) || s.title || 'Source'}
                </a>
              ))}
            </p>
          )}
        </section>
      )}

      {(oneLiner || baToday || baWith || stepsDetailed.length > 0 || howItWorks || offerWhat || whatWeBuild.length > 0 || whatTheyGive.length > 0) && (
        <section className="opp-sec" aria-label="What we would do for them">
          <h3 className="opp-h">What we’d do for them</h3>
          {(oneLiner || offerWhat) && <p className={oneLiner ? 'opp-lead' : 'opp-para'}>{oneLiner || offerWhat}</p>}
          {(baToday || baWith) && (
            <div className="opp-ba">
              {baToday && (
                <div className="opp-ba-c">
                  <span className="opp-k">Today</span>
                  <p className="opp-para">{baToday}</p>
                </div>
              )}
              {baWith && (
                <div className="opp-ba-c opp-ba-with">
                  <span className="opp-k">With us</span>
                  <p className="opp-para">{baWith}</p>
                </div>
              )}
            </div>
          )}
          {howItWorks && !(baToday || baWith) && (
            <div className="opp-sub">
              <span className="opp-k">How it works</span>
              <p className="opp-para">{howItWorks}</p>
            </div>
          )}
          {stepsDetailed.length > 0 && (
            <div className="opp-sub">
              <span className="opp-k">Step by step</span>
              <ol className="opp-dsteps">
                {(allSteps ? stepsDetailed : stepsDetailed.slice(0, 2)).map((s, i) => {
                  const h = finite(s.owner_hours)
                  const when = str(s.when)
                  return (
                    <li key={i}>
                      {str(s.title) && <b className="opp-dt">{str(s.title)}</b>}
                      {str(s.what_happens) && <span className="opp-dw">{str(s.what_happens)}</span>}
                      {(h !== null || when) && (
                        <span className="opp-step-meta">
                          {h !== null && <span className="num">{+h.toFixed(1)} h</span>}
                          {h !== null && when && ' · '}
                          {when}
                        </span>
                      )}
                    </li>
                  )
                })}
              </ol>
              {stepsDetailed.length > 2 && (
                <button type="button" className="opp-toggle" aria-expanded={allSteps} onClick={() => setAllSteps((v) => !v)}>
                  {allSteps ? 'Show fewer steps' : `Show all ${stepsDetailed.length} steps`}
                </button>
              )}
            </div>
          )}
          {whatWeBuild.length > 0 && (
            <div className="opp-sub">
              <span className="opp-k">What we’d build</span>
              <ul className="opp-bullets">
                {whatWeBuild.map((t, i) => (
                  <li key={i}>{t}</li>
                ))}
              </ul>
            </div>
          )}
          {whatTheyGive.length > 0 && (
            <div className="opp-sub">
              <span className="opp-k">What they’d give us</span>
              <ul className="opp-bullets">
                {whatTheyGive.map((t, i) => (
                  <li key={i}>{t}</li>
                ))}
              </ul>
            </div>
          )}
          {setupDays !== null && (
            <p className="opp-setup">
              Setup: <Num>{+setupDays.toFixed(1)}</Num> {setupDays === 1 ? 'day' : 'days'}
            </p>
          )}
        </section>
      )}

      {hasPain && (
        <section className="opp-sec opp-pain" aria-label="The problem and what it costs">
          <h3 className="opp-h">What it costs them</h3>
          {(painToday !== null || painTask) && (
            <p className="opp-pain-h">
              {painToday !== null ? (
                <>
                  Today: ~<Num>{+painToday.toFixed(1)} h</Num>/week{painTask ? ` on ${painTask}` : ''}
                  {painWith !== null && (
                    <>
                      {' → '}with us ~<Num>{+painWith.toFixed(1)} h</Num>/week
                    </>
                  )}
                </>
              ) : (
                <>Today: {painTask}</>
              )}
            </p>
          )}
          {painValue !== null && (
            <p className="opp-pain-v">
              Worth ~<Num>{euros(painValue)}</Num>/month to them
            </p>
          )}
          {painLost !== null && painLost > 0 && (
            <p className="opp-exp-sub">
              Plus about <Num>{euros(painLost)}</Num>/month in lost revenue
            </p>
          )}
          {painEvidence.length > 0 && (
            <p className="opp-srcs">
              {painEvidence.map((e, i) => (
                <a key={i} href={e.url} target="_blank" rel="noopener noreferrer" className="opp-src">
                  {domain(e.url) || e.title || 'Source'}
                </a>
              ))}
            </p>
          )}
        </section>
      )}

      {isWebsite ? (
        <div className="opp-exp">
          <span className="opp-k">If they say yes</span>
          {oneOff !== null ? (
            <>
              <b className="num opp-exp-v">
                {euros(oneOff)}
                <span className="opp-exp-unit"> one-off</span>
              </b>
              {recurring !== null && recurring > 0 && (
                <p className="opp-exp-sub">
                  + <Num>{euros(recurring)}</Num>/month hosting &amp; updates
                </p>
              )}
            </>
          ) : (
            <p className="opp-exp-sub">Price not set yet.</p>
          )}
          {payGet && <p className="opp-exp-sub">{payGet}</p>}
          {addon && (addonName || addonLine) && (
            <p className="opp-addon">
              <span className="opp-k">Add-on</span>
              {addonName && <b>{addonName}</b>}
              {addonMonthly !== null && addonMonthly > 0 && (
                <>
                  {' · '}
                  <Num>{euros(addonMonthly)}</Num>/month
                </>
              )}
              {addonLine && <span className="opp-addon-l">{addonLine}</span>}
            </p>
          )}
          {(time || chancePct !== null) && (
            <p className="opp-exp-sub">
              {joinDot([time, chancePct !== null ? <>Chance they say yes: <Num>{chancePct}%</Num> ({chanceNote})</> : null])}
            </p>
          )}
        </div>
      ) : (
      <div className="opp-exp">
        {yearIfYes !== null ? (
          <>
            <span className="opp-k">If they say yes</span>
            <b className="num opp-exp-v">{euros(yearIfYes)}</b>
            <p className="opp-exp-sub">
              in the first year: {setup !== null && <><Num>{euros(setup)}</Num> setup</>}
              {setup !== null && monthly !== null && ' + '}
              {monthly !== null && <><Num>{euros(monthly)}</Num> × 12 months</>}
            </p>
            {(time || perHourIfYes !== null) && (
              <p className="opp-exp-sub">
                {joinDot([time, perHourIfYes !== null ? <><Num>{euros(perHourIfYes)}</Num> per hour of your time</> : null])}
              </p>
            )}
            {chancePct !== null && (
              <p className="opp-exp-sub">
                Chance they say yes: <Num>{chancePct}%</Num> ({chanceNote})
              </p>
            )}
            {evShown !== null && chancePct !== null && (
              <p className="opp-exp-note">
                Average value <Num>{euros(evShown)}</Num> = <Num>{chancePct}%</Num> × <Num>{euros(yearIfYes)}</Num>.
                Odysseus uses it to rank cards; it isn’t what you’d earn.
              </p>
            )}
          </>
        ) : (
          <>
            <span className="opp-k">Expected over 12 months</span>
            <b className="num opp-exp-v">{euros(evShown)}</b>
            {(price || chance || time || rate) && <p className="opp-exp-sub">{joinDot([price, chance, time, rate])}</p>}
          </>
        )}
        {(paySetup !== null || payMonthly !== null || payGet) && (
          <div className="opp-pay">
            <span className="opp-k">What they’d pay</span>
            {(paySetup !== null || payMonthly !== null) && (
              <p className="opp-pay-v">
                {paySetup !== null && (
                  <>
                    <Num>{euros(paySetup)}</Num> setup
                  </>
                )}
                {paySetup !== null && payMonthly !== null && ' + '}
                {payMonthly !== null && (
                  <>
                    <Num>{euros(payMonthly)}</Num>/month
                  </>
                )}
              </p>
            )}
            {sharePct !== null && (
              <p className="opp-exp-sub">
                Price is <Num>{sharePct}%</Num> of what it saves them
              </p>
            )}
            {payGet && <p className="opp-exp-sub">{payGet}</p>}
          </div>
        )}
      </div>
      )}

      {evidence.length > 0 || str(p.why) ? (
        <details className="opp-more">
          <summary>Why now{evidence.length > 0 && <> · evidence <span className="num">{evidence.length}</span></>}</summary>
          {str(p.why) && <p className="opp-why opp-why-in">{str(p.why)}</p>}
          {evidence.length > 0 && (
            <ul className="opp-list">
              {evidence.map((e, i) => {
                const url = safeUrl(e.source_url)
                const host = domain(e.source_url)
                return (
                  <li key={i}>
                    <span>{str(e.claim) || str(e.source_title)}</span>
                    {url && (
                      <a href={url} target="_blank" rel="noopener noreferrer" className="opp-src">
                        {host || str(e.source_title) || 'Source'}
                      </a>
                    )}
                  </li>
                )
              })}
            </ul>
          )}
        </details>
      ) : null}

      {plan.length > 0 && (
        <details className="opp-more">
          <summary>
            What has to be done <span className="num">{plan.length}</span>
          </summary>
          <ol className="opp-list opp-steps">
            {plan.map((s, i) => {
              const h = finite(s.owner_hours)
              const when = str(s.when)
              return (
                <li key={i}>
                  <span>{str(s.step)}</span>
                  {(h !== null || when) && (
                    <span className="opp-step-meta">
                      {h !== null && (<><Num>{+h.toFixed(1)}</Num> h</>)}
                      {h !== null && when && ' · '}
                      {when}
                    </span>
                  )}
                </li>
              )
            })}
          </ol>
        </details>
      )}

      {terms.length > 0 && (
        <details className="opp-more">
          <summary>Words on this card</summary>
          <dl className="opp-terms">
            {terms.map((t, i) => (
              <div key={i}>
                <dt>{str(t.term)}</dt>
                <dd>{str(t.meaning)}</dd>
              </div>
            ))}
          </dl>
        </details>
      )}

      {risks.length > 0 && (
        <section className="opp-sec opp-risks" aria-label="Risks">
          <h3 className="opp-h">Risks</h3>
          <ul className="opp-bullets">
            {risks.map((t, i) => (
              <li key={i}>{t}</li>
            ))}
          </ul>
        </section>
      )}

      {(subject || body) && (
        <section className="opp-draft" aria-label="Draft message">
          <div className="opp-draft-top">
            <span className="opp-k">{isForm ? 'Message for the form' : 'Draft email'}</span>
            <button type="button" className="opp-copy" aria-live="polite" onClick={() => void copy()}>
              {copied ? 'Copied' : langName && lang !== 'en' ? `Copy ${langName}` : 'Copy'}
            </button>
          </div>
          {hasTr && (
            <div className="opp-seg" role="group" aria-label="Show draft as">
              <button type="button" aria-pressed={!showOriginal} onClick={() => setShowOriginal(false)}>
                English
              </button>
              <button type="button" aria-pressed={showOriginal} onClick={() => setShowOriginal(true)}>
                Original{lang ? ` (${lang.toUpperCase()})` : ''}
              </button>
            </div>
          )}
          {hasTr && !showOriginal ? (
            <>
              <span className="opp-k">For you to read (English)</span>
              {trSubject && <p className="opp-subject">{trSubject}</p>}
              {trBody && <p className="opp-body" lang="en">{trBody}</p>}
            </>
          ) : (
            <>
              {subject && (
                <p className="opp-subject" lang={lang || undefined}>
                  {subject}
                </p>
              )}
              {body && (
                <p className="opp-body" lang={lang || undefined}>
                  {body}
                </p>
              )}
            </>
          )}
          {hasTr && langName && lang !== 'en' && (
            <p className="opp-note opp-sendlang">
              <span className="tag">{lang.toUpperCase()}</span> Will be sent in {langName}
            </p>
          )}
          {!hasTr && lang && <span className="tag opp-tag">{lang.toUpperCase()}</span>}
        </section>
      )}
      {str(p.compliance_note) && <p className="opp-note">{str(p.compliance_note)}</p>}

      {sent ? (
        <div className="opp-sent">
          <p className="opp-sent-t">
            <i className="dot" aria-hidden="true" /> Sent · mark outcome
          </p>
          {opportunityId !== null ? (
            <OutcomePicker opportunityId={opportunityId} outcomes={[]} />
          ) : (
            <p className="hint">Outcome tracking is unavailable for this card.</p>
          )}
        </div>
      ) : step === 'opened' ? (
        <div className="opp-ask" role="group" aria-label="Confirm">
          <p className="opp-ask-t">Did you send it?</p>
          <div className="actions">
            <button type="button" className="btn btn-primary" disabled={disabled} onClick={confirmSent}>
              {busy === 'approve' ? 'Saving…' : 'Yes, I sent it'}
            </button>
            <button type="button" className="btn" disabled={disabled} onClick={openChannel}>
              Open again
            </button>
            <button type="button" className="btn" disabled={disabled} onClick={() => setStep('idle')}>
              Not yet
            </button>
          </div>
        </div>
      ) : (
        <>
          {step === 'edit' && (
            <form
              className="opp-form"
              onSubmit={(e) => {
                e.preventDefault()
                if (instruction.trim()) edit()
              }}
            >
              <label className="opp-label" htmlFor={`e${approval.id}`}>
                What should change?
              </label>
              <input
                id={`e${approval.id}`}
                className="input"
                autoFocus
                autoComplete="off"
                enterKeyHint="send"
                placeholder="e.g. shorter, more formal…"
                value={instruction}
                disabled={disabled}
                onChange={(e) => setInstruction(e.target.value)}
              />
              <div className="actions">
                <button type="submit" className="btn btn-primary" disabled={disabled || !instruction.trim()}>
                  {busy === 'edit' ? (
                    <>
                      <Spinner label="Rewriting" /> Rewriting…
                    </>
                  ) : (
                    'Rewrite'
                  )}
                </button>
                <button type="button" className="btn" disabled={disabled} onClick={() => setStep('idle')}>
                  Cancel
                </button>
              </div>
            </form>
          )}
          {step === 'reject' && (
            <form
              className="opp-form"
              onSubmit={(e) => {
                e.preventDefault()
                reject()
              }}
            >
              <label className="opp-label" htmlFor={`r${approval.id}`}>
                Why not? <span className="opp-opt">Optional</span>
              </label>
              <input
                id={`r${approval.id}`}
                className="input"
                autoFocus
                autoComplete="off"
                enterKeyHint="done"
                placeholder="e.g. too far away…"
                value={reason}
                disabled={disabled}
                onChange={(e) => setReason(e.target.value)}
              />
              <div className="actions">
                <button type="submit" className="btn btn-danger-outline" disabled={disabled}>
                  {busy === 'reject' ? 'Declining…' : 'Decline'}
                </button>
                <button type="button" className="btn" disabled={disabled} onClick={() => setStep('idle')}>
                  Cancel
                </button>
              </div>
            </form>
          )}
          {step === 'idle' && (
            <div className="actions opp-actions">
              <button
                type="button"
                className="btn btn-primary opp-send"
                disabled={disabled}
                onClick={openChannel}
                aria-describedby={`ns${approval.id}`}
              >
                {isForm ? 'Open form' : mailto ? 'Send' : 'Mark as sent'}
              </button>
              <button type="button" className="btn" disabled={disabled} onClick={() => setStep('edit')}>
                Edit
              </button>
              <button type="button" className="btn" disabled={disabled} onClick={() => setStep('reject')}>
                No
              </button>
            </div>
          )}
          {step === 'idle' && (
            <p className="opp-note" id={`ns${approval.id}`}>
              {isForm
                ? 'Opens the contact form. Paste the copied message there. You send it yourself.'
                : mailto
                  ? 'Opens your mail app with the draft. Odysseus never sends anything itself.'
                  : 'No address found. Copy the draft and send it yourself.'}
            </p>
          )}
        </>
      )}
    </article>
  )
}

/* ---------- Spend proposal ---------- */

function DecisionButtons({
  yes,
  no,
  busy,
  onYes,
  onNo,
}: {
  yes: string
  no: string
  busy: string | null
  onYes: () => void
  onNo: () => void
}) {
  return (
    <div className="actions">
      <button type="button" className="btn btn-primary" disabled={busy !== null} onClick={onYes}>
        {busy === 'approve' ? 'Saving…' : yes}
      </button>
      <button type="button" className="btn" disabled={busy !== null} onClick={onNo}>
        {busy === 'reject' ? 'Saving…' : no}
      </button>
    </div>
  )
}

export function SpendProposalCard({ approval, onSettled }: CardProps) {
  const { busy, run } = useDecide(approval)
  const p = approval.payload
  const cost = finite(p.est_cost_eur)
  const ret = p.expected_return
  const retNum = finite(ret)
  const decide = (decision: 'approve' | 'reject') =>
    void run(decision, async () => {
      await api.decide(approval.id, { decision })
      onSettled(decision === 'approve' ? 'Noted: worth spending. Nothing was bought.' : 'Noted: not now.', approval.id)
    })
  return (
    <article className="card opp" aria-label={str(p.title) || approval.title}>
      <header className="opp-head">
        <h2 className="opp-name">{str(p.title) || approval.title || 'Spend proposal'}</h2>
      </header>
      <dl className="opp-facts">
        <div>
          <dt>Cost</dt>
          <dd className="num">{euros(cost)}</dd>
        </div>
        <div>
          <dt>Expected return</dt>
          <dd className={retNum !== null ? 'num' : 'opp-dd-text'}>{retNum !== null ? euros(retNum) : plainValue(ret) || '—'}</dd>
        </div>
      </dl>
      {str(p.why) && <p className="opp-why">{str(p.why)}</p>}
      <DecisionButtons yes="Worth spending" no="Not now" busy={busy} onYes={() => decide('approve')} onNo={() => decide('reject')} />
      <p className="opp-note">Only records your decision. Nothing is bought.</p>
    </article>
  )
}

/* ---------- Test plan ---------- */

export function TestPlanCard({ approval, onSettled }: CardProps) {
  const { busy, run } = useDecide(approval)
  const p = approval.payload
  const rows = fieldRows(p, ['title'])
  const decide = (decision: 'approve' | 'reject') =>
    void run(decision, async () => {
      await api.decide(approval.id, { decision })
      onSettled(decision === 'approve' ? 'Test approved.' : 'Noted: not now.', approval.id)
    })
  return (
    <article className="card opp" aria-label={str(p.title) || approval.title}>
      <header className="opp-head">
        <h2 className="opp-name">{str(p.title) || approval.title || 'Test plan'}</h2>
        <p className="opp-where">Test plan</p>
      </header>
      <FieldList rows={rows} />
      <DecisionButtons yes="Run the test" no="Not now" busy={busy} onYes={() => decide('approve')} onNo={() => decide('reject')} />
      <p className="opp-note">Only records your decision. You do any outreach yourself.</p>
    </article>
  )
}

/* ---------- Code proposal ---------- */

export function CodeProposalCard({ approval, onSettled }: CardProps) {
  const { busy, run } = useDecide(approval)
  const p = approval.payload
  const decide = (decision: 'approve' | 'reject') =>
    void run(decision, async () => {
      const result = await api.decide(approval.id, { decision })
      onSettled(
        decision === 'reject'
          ? 'Noted: not now.'
          : result.status === 'failed'
            ? 'Could not record the proposal.'
            : result.result.accepted === true
              ? 'Proposal added to the playbook.'
              : 'Proposal approved in dry run.',
        approval.id,
      )
    })
  return (
    <article className="card opp" aria-label={str(p.title) || approval.title}>
      <header className="opp-head">
        <h2 className="opp-name">{str(p.title) || approval.title || 'Code proposal'}</h2>
      </header>
      {str(p.why) && (
        <div className="opp-block">
          <span className="opp-k">Why</span>
          <p className="opp-text">{str(p.why)}</p>
        </div>
      )}
      {str(p.change) && (
        <div className="opp-block">
          <span className="opp-k">Change</span>
          <p className="opp-text">{str(p.change)}</p>
        </div>
      )}
      <DecisionButtons yes="Build it" no="Not now" busy={busy} onYes={() => decide('approve')} onNo={() => decide('reject')} />
    </article>
  )
}

/* ---------- Generic fallback (never the LinkedIn editor) ---------- */

function FieldList({ rows }: { rows: Row[] }) {
  if (rows.length === 0) return null
  return (
    <div className="opp-fields">
      {rows.map((r) => (
        <div key={r.key} className="opp-block">
          <span className="opp-k">{r.label}</span>
          <p className="opp-text">{r.text}</p>
        </div>
      ))}
    </div>
  )
}

export function GenericApprovalCard({ approval, onSettled }: CardProps) {
  const { busy, run } = useDecide(approval)
  const rows = fieldRows(approval.payload, ['title'])
  const decide = (decision: 'approve' | 'reject') =>
    void run(decision, async () => {
      const result = await api.decide(approval.id, { decision, payload_hash: approval.payload_hash })
      onSettled(decision === 'reject' ? 'Declined.' : result.status === 'failed' ? 'Approval failed.'
        : result.result.dry_run ? 'Approved in dry run.' : 'Approved.', approval.id)
    })
  return (
    <article className="card opp" aria-label={approval.title || 'Approval'}>
      <header className="opp-head">
        <h2 className="opp-name">{str(approval.payload.title) || approval.title || 'Approval'}</h2>
        <p className="opp-where">{label(approval.kind)}</p>
      </header>
      <FieldList rows={rows} />
      <DecisionButtons yes="Approve" no="Decline" busy={busy} onYes={() => decide('approve')} onNo={() => decide('reject')} />
    </article>
  )
}

/* ---------- Code merge: Odysseus built a change to Olympus ---------- */

function diffLineClass(line: string): string {
  if (line.startsWith('+++') || line.startsWith('---') || line.startsWith('diff ') || line.startsWith('index ')) return 'cm-l cm-meta'
  if (line.startsWith('@@')) return 'cm-l cm-hunk'
  if (line.startsWith('+')) return 'cm-l cm-add'
  if (line.startsWith('-')) return 'cm-l cm-del'
  return 'cm-l'
}

function DiffBlock({ diff }: { diff: string }) {
  const lines = diff.replace(/\n$/, '').split('\n')
  return (
    <div className="cm-diff" role="region" aria-label="Code change" tabIndex={0}>
      <pre>
        {lines.map((line, i) => (
          <span key={i} className={diffLineClass(line)}>
            {line || ' '}
          </span>
        ))}
      </pre>
    </div>
  )
}

function CheckIcon() {
  return (
    <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M3.5 8.5l3 3 6-7" />
    </svg>
  )
}
function CrossIcon() {
  return (
    <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
      <path d="M4 4l8 8M12 4l-8 8" />
    </svg>
  )
}

export function CodeMergeCard({ approval, onSettled }: CardProps) {
  const { busy, run } = useDecide(approval)
  const p = approval.payload as CodeMergePayload
  const title = str(p.title) || approval.title.replace(/^Odysseus built:\s*/, '') || 'a change'
  const bullets = Array.isArray(p.what_changed) ? p.what_changed.map((b) => str(b)).filter(Boolean) : []
  const files: CodeMergeFile[] = Array.isArray(p.files) ? p.files.filter(isRecord) : []
  const outside = files.filter((f) => f.outside_own_folder === true)
  const showOutside = p.outside_own_folder === true || outside.length > 0
  const tests = isRecord(p.tests) ? p.tests : null
  const testsKnown = tests !== null && typeof tests.passed === 'boolean'
  const testsPassed = tests?.passed === true
  const summary = str(tests?.summary)
  const diff = str(p.diff)
  const [error, setError] = useState<string | null>(null)
  const [rejecting, setRejecting] = useState(false)
  const [reason, setReason] = useState('')

  const doApprove = () =>
    void run('approve', async () => {
      setError(null)
      try {
        await api.approveMerge(approval.id)
      } catch (e) {
        const st = (e as { status?: number }).status
        if (st === 409 || st === 422) {
          setError((e as Error).message)
          return
        }
        throw e
      }
      onSettled('Merged. Olympus restarts when nothing is running.', approval.id)
    })
  const doReject = () =>
    void run('reject', async () => {
      await api.rejectMerge(approval.id, reason.trim() || undefined)
      onSettled('Rejected. The change was thrown away.', approval.id)
    })

  return (
    <article className="card opp cm" aria-label={`Odysseus built: ${title}`}>
      <header className="opp-head">
        <h2 className="opp-name">Odysseus built: {title}</h2>
        <p className="opp-where">Change to Olympus</p>
      </header>

      {str(p.why) && (
        <div className="opp-block">
          <span className="opp-k">Why</span>
          <p className="opp-text">{str(p.why)}</p>
        </div>
      )}

      {bullets.length > 0 && (
        <div className="opp-block">
          <span className="opp-k">What changed</span>
          <ul className="cm-bullets">
            {bullets.map((b, i) => (
              <li key={i}>{b}</li>
            ))}
          </ul>
        </div>
      )}

      {showOutside && (
        <div className="cm-warn" role="note">
          <strong>Also changes other parts of Olympus</strong>
          {outside.length > 0 && (
            <ul>
              {outside.map((f, i) => (
                <li key={i} className="num">
                  {str(f.path) || 'unknown file'}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}

      {files.length > 0 && (
        <div className="opp-block">
          <span className="opp-k">Files</span>
          <ul className="cm-files">
            {files.map((f, i) => (
              <li key={i}>
                <span className="cm-path num">{str(f.path) || 'unknown file'}</span>
                <span className="cm-counts num">
                  {finite(f.added) !== null && <span className="cm-plus">+{finite(f.added)}</span>}
                  {finite(f.removed) !== null && <span className="cm-minus">{'\u2212'}{finite(f.removed)}</span>}
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}

      {testsKnown ? (
        <p className={testsPassed ? 'cm-tests' : 'cm-tests cm-tests-bad'}>
          {testsPassed ? <CheckIcon /> : <CrossIcon />}
          <span>
            {testsPassed ? 'Tests passed' : 'Tests failed'}
            {summary && (
              <>
                {' · '}
                <span className="num">{summary}</span>
              </>
            )}
          </span>
        </p>
      ) : (
        <p className="opp-note">No test result was recorded.</p>
      )}

      {diff && (
        <details className="cm-code">
          <summary>Show the code change</summary>
          <DiffBlock diff={diff} />
        </details>
      )}
      {p.diff_truncated === true && <p className="opp-note">Approval requires the full diff. This diff was truncated.</p>}
      {str(p.diff_stat) && <p className="cm-stat num">{str(p.diff_stat)}</p>}

      {error && (
        <p className="form-error" role="alert">
          {error}
        </p>
      )}

      {rejecting ? (
        <div className="cm-reject">
          <label className="label" htmlFor={`cm-r${approval.id}`}>
            Why not? (optional)
          </label>
          <textarea
            id={`cm-r${approval.id}`}
            className="input"
            rows={2}
            autoFocus
            value={reason}
            disabled={busy !== null}
            onChange={(e) => setReason(e.target.value)}
            placeholder="Odysseus learns from this"
          />
          <div className="actions">
            <button type="button" className="btn" disabled={busy !== null} onClick={() => setRejecting(false)}>
              Cancel
            </button>
            <button type="button" className="btn btn-danger-outline" disabled={busy !== null} onClick={doReject}>
              {busy === 'reject' ? 'Rejecting…' : 'Reject change'}
            </button>
          </div>
        </div>
      ) : (
        <div className="cm-actions">
          {/* Never offer to ship a change whose tests failed or weren't recorded. */}
          <button type="button" className="btn btn-primary" disabled={busy !== null || !testsPassed || p.diff_truncated === true} onClick={doApprove}
            title={testsPassed ? undefined : 'Tests must pass before this can go live'}>
            {busy === 'approve' ? 'Merging…' : testsPassed ? 'Approve and go live' : 'Tests must pass first'}
          </button>
          <button type="button" className="btn" disabled={busy !== null} onClick={() => setRejecting(true)}>
            Reject
          </button>
        </div>
      )}
      <p className="opp-note">Nothing changes until you approve.</p>
    </article>
  )
}
