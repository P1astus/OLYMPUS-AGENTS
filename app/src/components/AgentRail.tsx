import { useEffect, useRef } from 'react'
import { NavLink, useNavigate } from 'react-router-dom'
import type { AgentView } from '../agents'
import { useHub } from '../context/Hub'
import { SlidersIcon, SunIcon } from './Icons'
import { Orb } from './Orb'

export function AppHeader() {
  return (
    <header className="app-header">
      <span className="word">Olympus</span>
      <NavLink to="/settings" className="iconbtn" aria-label="Account and notifications">
        <SlidersIcon />
      </NavLink>
    </header>
  )
}

/** The agent switcher: Today first, then every agent. Selection comes from the route. */
export function AgentRail({ views, selected }: { views: AgentView[]; selected: string }) {
  const { pending, running } = useHub()
  const navigate = useNavigate()
  const ref = useRef<HTMLElement>(null)

  // Only scroll when the selected agent is partly hidden, and only the rail itself:
  // re-centring on every tap moved targets under the finger and ate quick taps on iOS.
  useEffect(() => {
    const rail = ref.current
    const el = rail?.querySelector<HTMLElement>('[aria-selected="true"]')
    if (!rail || !el) return
    const pad = 24
    const left = el.offsetLeft - rail.offsetLeft
    const right = left + el.offsetWidth
    if (left < rail.scrollLeft + pad) rail.scrollTo({ left: Math.max(0, left - pad) })
    else if (right > rail.scrollLeft + rail.clientWidth - pad * 2) rail.scrollTo({ left: right - rail.clientWidth + pad * 2 })
  }, [selected])

  const countFor = (v: AgentView) => (v.backendId ? pending.filter((p) => p.agent === v.backendId).length : 0)
  const total = pending.length
  const badge = (n: number) => (n > 99 ? '99+' : String(n))

  return (
    <div className="rail-wrap">
    <nav ref={ref} className="rail" role="tablist" aria-label="Agents">
      <button
        type="button"
        role="tab"
        className="ag"
        aria-selected={selected === 'today'}
        aria-label={`Today${total ? `, ${total} need you` : ''}`}
        onClick={() => navigate('/today')}
      >
        <span className="ring">
          <span className="today">
            <SunIcon />
          </span>
          {total > 0 && <span className="badge num">{badge(total)}</span>}
        </span>
        <span className="nm">Today</span>
      </button>
      {views.map((v) => {
        const n = countFor(v)
        const working = !!v.backendId && running.has(v.backendId)
        return (
          <button
            key={v.id}
            type="button"
            role="tab"
            className={v.live ? 'ag' : 'ag soon'}
            aria-selected={selected === v.id}
            aria-label={`${v.name}, ${v.job}${n ? `, ${n} need you` : ''}${working ? ', working' : ''}${v.live ? '' : ', coming soon'}`}
            onClick={() => navigate(v.live ? `/a/${v.id}/brief` : `/a/${v.id}`)}
          >
            <span className="ring">
              <Orb agent={v} size={54} working={working} />
              {working && <span className="work" />}
              {n > 0 && <span className="badge num">{badge(n)}</span>}
            </span>
            <span className="nm">{v.name}</span>
          </button>
        )
      })}
    </nav>
    </div>
  )
}
