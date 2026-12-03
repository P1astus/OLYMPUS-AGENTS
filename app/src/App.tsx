import { useEffect, useMemo, useState } from 'react'
import { HashRouter, Navigate, Route, Routes, useLocation } from 'react-router-dom'
import { resolveAgents } from './agents'
import { cx } from './util'
import { checkTailscaleTrust, getPasscode, UNAUTHORIZED_EVENT } from './api'
import { AlertBanners, Toasts } from './components/Banners'
import { AgentRail, AppHeader } from './components/AgentRail'
import { AskBar } from './components/AskBar'
import { ChatProvider } from './context/Chat'
import { HubProvider, useHub } from './context/Hub'
import { AgentScreen } from './screens/AgentScreen'
import { Login } from './screens/Login'
import { GlobalSettings } from './screens/Settings'
import { Today } from './screens/Today'

function Frame() {
  const { agents } = useHub()
  const { pathname } = useLocation()
  const views = useMemo(() => resolveAgents(agents), [agents])
  const m = /^\/a\/([^/]+)(?:\/([^/]+))?/.exec(pathname)
  const selected = pathname === '/today' ? 'today' : (m?.[1] ?? '')
  const chatMode = m?.[2] === 'chat'
  const askTarget =
    pathname === '/today' ? views.find((v) => v.live) : m?.[2] === 'brief' ? views.find((v) => v.id === m[1] && v.live) : undefined

  return (
    <div className="app">
      <AlertBanners />
      <main className={cx('main', chatMode && 'main-fixed', askTarget && 'has-ask')}>
        <div className="top">
          <AppHeader />
          <AgentRail views={views} selected={selected} />
          <div className="divider" />
        </div>
        <div className="route">
          <Routes>
            <Route path="/today" element={<Today views={views} />} />
            <Route path="/a/:agent" element={<AgentScreen views={views} />} />
            <Route path="/a/:agent/:tab" element={<AgentScreen views={views} />} />
            <Route path="/settings" element={<GlobalSettings />} />
            <Route path="/chat" element={<Navigate to="/a/momus/chat" replace />} />
            <Route path="/activity" element={<Navigate to="/a/momus/activity" replace />} />
            <Route path="/approvals" element={<Navigate to="/today" replace />} />
            <Route path="*" element={<Navigate to="/today" replace />} />
          </Routes>
        </div>
      </main>
      {askTarget && <AskBar agentId={askTarget.id} name={askTarget.name} />}
      <Toasts />
    </div>
  )
}

function Shell() {
  // iOS doesn't resize the layout viewport for the keyboard; track the visual viewport instead.
  useEffect(() => {
    const vv = window.visualViewport
    if (!vv) return
    const set = () => {
      document.documentElement.style.setProperty('--vvh', `${vv.height}px`)
      // keyboard open: the chat gets the room, the rail steps aside
      document.documentElement.dataset.kb = vv.height < window.innerHeight - 100 ? 'open' : ''
      if (vv.height < window.innerHeight - 100) window.scrollTo(0, 0)
    }
    set()
    vv.addEventListener('resize', set)
    return () => {
      vv.removeEventListener('resize', set)
      document.documentElement.style.removeProperty('--vvh')
      delete document.documentElement.dataset.kb
    }
  }, [])

  return (
    <HubProvider>
      <ChatProvider>
        <Frame />
      </ChatProvider>
    </HubProvider>
  )
}

export default function App() {
  const [authed, setAuthed] = useState(() => !!getPasscode())
  const [expired, setExpired] = useState(false)
  // Devices signed in to the owner's Tailscale account skip the passcode.
  const [checking, setChecking] = useState(() => !getPasscode())

  useEffect(() => {
    if (!checking) return
    let cancelled = false
    void checkTailscaleTrust().then((trusted) => {
      if (cancelled) return
      if (trusted) setAuthed(true)
      setChecking(false)
    })
    return () => {
      cancelled = true
    }
  }, [checking])

  useEffect(() => {
    const onUnauth = (e: Event) => {
      setAuthed(false)
      setExpired((e as CustomEvent<string | null>).detail !== 'logout')
    }
    window.addEventListener(UNAUTHORIZED_EVENT, onUnauth)
    return () => window.removeEventListener(UNAUTHORIZED_EVENT, onUnauth)
  }, [])

  if (!authed && checking) return null
  if (!authed) {
    return (
      <Login
        expired={expired}
        onSuccess={() => {
          setExpired(false)
          setAuthed(true)
        }}
      />
    )
  }
  return (
    <HashRouter>
      <Shell />
    </HashRouter>
  )
}
