import { Link } from 'react-router-dom'
import type { Brief, OffersPayload } from '../../api'
import { ErrorNote, Loading } from '../../components/Bits'
import { OfferSet } from '../../components/Offers'
import { useBriefs } from '../../hooks/useBriefs'
import { isRecord } from '../../briefUtil'
import { str, timeAgo, truncate } from '../../util'

function searchTitle(b: Brief, d: OffersPayload): string {
  return truncate(str(d.request?.query) || str(b.title) || 'Search', 140)
}

export function KairosBrief() {
  const { briefs, error, reload } = useBriefs('kairos', 12, { markRead: true })
  const searches = (briefs ?? []).filter((b) => b.kind === 'on_demand' || isRecord(b.data))

  return (
    <div className="body brief-view">
      {error && !briefs && <ErrorNote message={error} onRetry={() => void reload()} />}
      {!briefs && !error && <Loading />}
      {briefs && searches.length === 0 && (
        <p className="empty-line">
          No searches yet. Ask Kairos in <Link to="/a/kairos/chat">Chat</Link> for a flight or a product.
        </p>
      )}
      {searches.map((b, i) => {
        const d = (isRecord(b.data) ? b.data : {}) as OffersPayload
        return (
          <section key={b.id} className="search" aria-label={searchTitle(b, d)}>
            <header className="search-head">
              <h2 className="search-title">{searchTitle(b, d)}</h2>
              <time className="num" dateTime={b.created_at}>
                {timeAgo(b.created_at)}
              </time>
            </header>
            {b.summary && i === 0 && <p className="search-sum">{b.summary}</p>}
            <OfferSet data={d} />
          </section>
        )
      })}
    </div>
  )
}
