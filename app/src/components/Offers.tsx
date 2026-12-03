import { useId, useState } from 'react'
import type { FlightLayover, Offer, OfferCost, OffersPayload, Unverified } from '../api'
import { asArray, domain, eur, fmtMoney } from '../briefUtil'
import { hhmm, safeUrl, str } from '../util'
import { ChevronIcon } from './Icons'

/* Kairos result cards: used in the Brief list and inside the chat. Every field may be missing. */

const MODE: Record<string, string> = { train: 'by train', car: 'by car', bus: 'by bus', bike: 'by bike', taxi: 'by taxi' }

function flightDate(iso: string | null | undefined) {
  if (!iso) return ''
  const dateOnly = iso.length === 10
  const d = new Date(dateOnly ? `${iso}T00:00:00` : iso)
  if (Number.isNaN(d.getTime())) return ''
  const day = d.toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short' })
  if (dateOnly) return day
  const time = d.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit', hour12: false })
  return <>{day} · <span className="num">{time}</span></>
}

function checkedAt(o: Offer): string | null {
  return o.read_at ? hhmm(o.read_at) : null
}

function flightDuration(minutes: number): string {
  const hours = Math.floor(minutes / 60)
  const rest = minutes % 60
  return [hours ? `${hours}h` : '', rest || !hours ? `${rest}m` : ''].filter(Boolean).join('\u202f')
}

function FlightDetails({ stops, layovers, duration }: {
  stops?: number
  layovers?: FlightLayover[]
  duration?: number | null
}) {
  if (stops == null && duration == null) return null
  return (
    <p className="offer-sub">
      {stops === 0 ? 'Direct' : stops != null && (
        <><span className="num">{stops}</span> {stops === 1 ? 'stop' : 'stops'}</>
      )}
      {layovers?.map((stop, index) => (
        <span key={index}> · {stop.airport} <span className="num">{flightDuration(stop.minutes)}</span></span>
      ))}
      {duration != null && (
        <>{stops != null && ' · '}<span className="num">{flightDuration(duration)}</span> total</>
      )}
    </p>
  )
}

function flightLinkLabel(source: string | null | undefined, link: string, airline?: string) {
  const host = domain(link)
  if (host === 'ryanair.com') return 'Open on Ryanair'
  if (source === 'google' && host === 'google.com') return 'Open in Google Flights'
  return `Open on ${str(airline) || 'airline'}`
}

function FlightCard({ o }: { o: Offer }) {
  const link = safeUrl(o.url)
  const returnLink = safeUrl(o.return_url)
  const ap = o.airport
  const bag = typeof o.bag_fee_eur_est === 'number' && o.bag_fee_eur_est > 0
  const checked = checkedAt(o)
  const priceNote = str(o.price_note)
  return (
    <li className="offer">
      <div className="offer-top">
        <b className="offer-title">{str(o.airline) || 'Flight'}</b>
        <span className="num offer-route">{str(o.route)}</span>
      </div>
      <p className="offer-sub">{flightDate(o.depart_at) || 'Date not confirmed'}</p>
      <FlightDetails stops={o.stops} layovers={o.layovers} duration={o.duration_min} />
      {o.return_at && (
        <>
          <p className="offer-sub">Return {flightDate(o.return_at)}</p>
          <FlightDetails stops={o.return_stops} layovers={o.return_layovers} duration={o.return_duration_min} />
        </>
      )}
      {ap && (ap.name || ap.minutes != null) && (
        <p className="offer-sub">
          {str(ap.name) || str(ap.iata)}
          {typeof ap.minutes === 'number' && (
            <>
              {' · '}
              <span className="num">
                {o.airport_travel_estimate ? '~' : ''}
                {ap.minutes}
              </span>{' min '}
              {MODE[str(ap.mode)] ?? ''}
            </>
          )}
        </p>
      )}
      <div className="offer-money">
        <div>
          <span className="offer-k">Fare</span>
          <span className="num">{eur(o.fare_eur)}</span>
          {bag && <span className="offer-k"> + <span className="num">{eur(o.bag_fee_eur_est)}</span> bag (est.)</span>}
          {o.bag_note && <span className="offer-k">{o.bag_note}</span>}
        </div>
        <div className="offer-total">
          <span className="offer-k">Total</span>
          <b className="num">{eur(o.total_eur)}</b>
        </div>
      </div>
      <div className="offer-foot">
        {(checked || priceNote) && (
          <span className="offer-k">
            {checked && <>Price checked <span className="num">{checked}</span></>}
            {checked && priceNote && ' · '}
            {priceNote}
          </span>
        )}
        {link && (
          <a className="offer-link" href={link} target="_blank" rel="noopener noreferrer">
            {flightLinkLabel(o.outbound_source ?? o.source, link, o.airline)}
            {returnLink && ' (outbound)'}
          </a>
        )}
        {returnLink && (
          <a className="offer-link" href={returnLink} target="_blank" rel="noopener noreferrer">
            {flightLinkLabel(o.return_source ?? o.source, returnLink, o.airline)} (return)
          </a>
        )}
      </div>
    </li>
  )
}

const COST_ROWS: Array<[keyof OfferCost, string]> = [
  ['item_eur', 'Item'],
  ['shipping_eur', 'Shipping'],
  ['vat_eur', 'VAT'],
  ['duty_eur', 'Duty'],
  ['fees_eur', 'Fees'],
]

function Breakdown({ cost }: { cost: OfferCost }) {
  const estimates = asArray<string>(cost.estimates).filter((e) => typeof e === 'string')
  return (
    <div className="breakdown">
      <dl>
        {COST_ROWS.filter(([k]) => typeof cost[k] === 'number').map(([k, label]) => (
          <div key={k}>
            <dt>{label}</dt>
            <dd className="num">{eur(cost[k] as number)}</dd>
          </div>
        ))}
      </dl>
      {estimates.length > 0 && (
        <ul className="est">
          {estimates.map((e, i) => (
            <li key={i}>
              <span className="est-tag">estimate</span> {e}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

function Total({
  label,
  cost,
  reason,
  open,
  onToggle,
  panelId,
}: {
  label: string
  cost: OfferCost | null | undefined
  reason: string | null | undefined
  open: boolean
  onToggle: () => void
  panelId: string
}) {
  if (!cost || typeof cost.total_eur !== 'number') {
    return (
      <div className="tot tot-none">
        <span className="offer-k">{label}</span>
        <span className="tot-reason">{str(reason) || 'No price'}</span>
      </div>
    )
  }
  const est = asArray<string>(cost.estimates).length > 0
  return (
    <button type="button" className="tot" aria-expanded={open} aria-controls={panelId} onClick={onToggle}>
      <span className="offer-k">{label}</span>
      <b className="num">{eur(cost.total_eur)}</b>
      <span className="offer-k tot-hint">
        {est ? 'estimate · ' : ''}
        {open ? 'Hide' : 'Details'}
      </span>
    </button>
  )
}

function ProductCard({ o }: { o: Offer }) {
  const [open, setOpen] = useState<'nl' | 'pl' | null>(null)
  const pid = useId()
  const link = safeUrl(o.url)
  const checked = checkedAt(o)
  const foreign = o.currency && o.currency !== 'EUR' && typeof o.price === 'number'
  const flags = asArray<string>(o.scam_flags).filter((f) => typeof f === 'string' && f)
  const shown = open === 'nl' ? o.to_nl : open === 'pl' ? o.to_pl : null
  const cond = str(o.condition)
  const priceNote = str(o.price_note)
  return (
    <li className="offer">
      <div className="offer-top">
        <b className="offer-title">{str(o.shop) || domain(o.url) || 'Shop'}</b>
        {cond && <span className="offer-cond">{cond.charAt(0).toUpperCase() + cond.slice(1)}</span>}
      </div>
      <p className="offer-name">{str(o.title) || 'Untitled listing'}</p>
      {(foreign || priceNote) && (
        <p className="offer-sub">
          {foreign && <>Listed at <span className="num">{fmtMoney(o.price, o.currency)}</span></>}
          {foreign && priceNote && ' · '}
          {priceNote}
        </p>
      )}
      <div className="tots">
        <Total label="To the Netherlands" cost={o.to_nl} reason={o.to_nl_reason} open={open === 'nl'} onToggle={() => setOpen(open === 'nl' ? null : 'nl')} panelId={pid} />
        <Total label="To Poland" cost={o.to_pl} reason={o.to_pl_reason} open={open === 'pl'} onToggle={() => setOpen(open === 'pl' ? null : 'pl')} panelId={pid} />
      </div>
      <div id={pid} className="reveal" data-open={shown ? 'true' : 'false'}>
        <div>{shown && <Breakdown cost={shown} />}</div>
      </div>
      {flags.length > 0 && <p className="offer-flag">Check this seller: {flags.join(', ')}</p>}
      {o.returns && <p className="offer-sub">{o.returns}</p>}
      <div className="offer-foot">
        {checked && <span className="offer-k">Price checked <span className="num">{checked}</span></span>}
        {link && (
          <a className="offer-link" href={link} target="_blank" rel="noopener noreferrer">
            Open on {str(o.shop) || domain(o.url) || 'shop'}
          </a>
        )}
      </div>
    </li>
  )
}

function Skipped({ items }: { items: Unverified[] }) {
  const [open, setOpen] = useState(false)
  const [routes, setRoutes] = useState(false)
  const id = useId()
  const real = items.filter((u) => !u.no_route)
  const noRoute = items.filter((u) => u.no_route)
  if (items.length === 0) return null
  const row = (u: Unverified, i: number) => {
    const link = safeUrl(u.url)
    const who = [str(u.shop) || str(u.airline), str(u.route)].filter(Boolean).join(' · ') || domain(u.url) || 'Unknown'
    return (
      <li key={i}>
        <span className="sk-who">{who}</span>
        <span className="sk-why">{str(u.reason) || 'Could not be read.'}</span>
        {link && (
          <a href={link} target="_blank" rel="noopener noreferrer">
            {domain(link) || 'Open'}
          </a>
        )}
      </li>
    )
  }
  return (
    <div className="skipped">
      <button type="button" className="disc" aria-expanded={open} aria-controls={id} onClick={() => setOpen(!open)}>
        <span className="chev" data-open={open}>
          <ChevronIcon />
        </span>
        {`Couldn’t check (${items.length})`}
      </button>
      <div id={id} className="reveal" data-open={open ? 'true' : 'false'}>
        <div>
          <ul className="sk-list">
            {real.map(row)}
            {noRoute.length > 0 && !routes && (
              <li>
                <button type="button" className="linkish" onClick={() => setRoutes(true)}>
                  + <span className="num">{noRoute.length}</span> route{noRoute.length === 1 ? '' : 's'} not flown
                </button>
              </li>
            )}
            {routes && noRoute.map(row)}
          </ul>
        </div>
      </div>
    </div>
  )
}

function Nearby({ items }: { items: Offer[] }) {
  if (items.length === 0) return null
  return (
    <div className="nearby">
      <span className="offer-k">Also nearby</span>
      <ul>
        {items.map((a, i) => {
          const link = safeUrl(a.url)
          const d = a.depart_at ? new Date(a.depart_at) : null
          const day = d && !Number.isNaN(d.getTime()) ? d.toLocaleDateString('en-GB', { day: 'numeric', month: 'short' }) : ''
          const body = (
            <>
              {str(a.airport?.name) || str(a.route)}
              {day && ` · ${day}`} · <span className="num">{eur(a.total_eur)}</span>
              {typeof a.airport?.minutes === 'number' && (
                <>
                  {' · '}
                  <span className="num">{a.airport.minutes} min</span> away
                </>
              )}
              {typeof a.saving_eur === 'number' && a.saving_eur > 0 && (
                <>
                  {' · saves '}
                  <span className="num">{eur(a.saving_eur)}</span>
                </>
              )}
            </>
          )
          return (
            <li key={i}>
              {link ? (
                <a href={link} target="_blank" rel="noopener noreferrer">
                  {body}
                </a>
              ) : (
                body
              )}
            </li>
          )
        })}
      </ul>
    </div>
  )
}

/** Offers, nearby flights and the "couldn't check" list for one search. */
export function OfferSet({ data }: { data: OffersPayload }) {
  const offers = asArray<Offer>(data.offers)
  const alts = asArray<Offer>(data.alternatives)
  const skipped = asArray<Unverified>(data.unverified)
  const polish = new Set(asArray<number>(data.offer_groups?.pl_only))
  const primary = offers.filter((_, index) => !polish.has(index))
  const polishOffers = offers.filter((_, index) => polish.has(index))
  return (
    <div className="offer-set">
      {offers.length === 0 ? (
        <p className="empty-line">No verified offers for this search.</p>
      ) : primary.length > 0 && (
        <ul className="offers">{primary.map((o, i) => (o.kind === 'flight' || o.airline ? <FlightCard key={i} o={o} /> : <ProductCard key={i} o={o} />))}</ul>
      )}
      {polishOffers.length > 0 && (
        <section aria-label="Poland-only delivery">
          <h3 className="offer-k">Poland-only delivery</h3>
          <ul className="offers">{polishOffers.map((o, i) => <ProductCard key={i} o={o} />)}</ul>
        </section>
      )}
      <Nearby items={alts} />
      <Skipped items={skipped} />
      {data.fx?.date && (
        <p className="offer-k fx">
          Exchange rates: ECB, <span className="num">{data.fx.date}</span>
        </p>
      )}
    </div>
  )
}
