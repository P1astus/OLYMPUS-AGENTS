import { useCallback, useEffect, useState } from 'react'
import { api, clearPasscode, linkedinOAuthUrl, UNAUTHORIZED_EVENT, type Agent, type AgentSettingsResponse, type CanvasToken } from '../api'
import { ErrorNote, Loading, Pill } from '../components/Bits'
import { canvasUserName, tokenStatus } from '../briefUtil'
import { CanvasTokenForm } from '../components/CanvasTokenForm'
import { SchemaForm } from '../components/SchemaForm'
import { Toggle } from '../components/Toggle'
import { useHub } from '../context/Hub'
import { enablePush, getPushState, isStandalone, type PushState } from '../push'

export function AgentSettings({ agentId }: { agentId: string }) {
  const { agents, agentsError, reloadAgents } = useHub()
  const agent = agents?.find((a) => a.name === agentId)
  return (
    <div className="screen">
      {agentsError && !agents && <ErrorNote message={agentsError} onRetry={() => void reloadAgents()} />}
      {!agents && !agentsError && <Loading />}
      {agent && <AgentCard agent={agent} />}
    </div>
  )
}

/** Device-level settings: notifications and logging out. */
export function GlobalSettings() {
  return (
    <div className="screen">
      <h1>Account</h1>
      <NotificationsCard />
      <section className="card">
        <h2>Log out</h2>
        <p className="hint">You will need your passcode to open Olympus again on this device.</p>
        <button
          type="button"
          className="btn btn-danger-outline"
          onClick={() => {
            clearPasscode()
            window.dispatchEvent(new CustomEvent(UNAUTHORIZED_EVENT, { detail: 'logout' }))
          }}
        >
          Log out
        </button>
      </section>
    </div>
  )
}

function AgentCard({ agent }: { agent: Agent }) {
  const { reloadAgents, toast } = useHub()
  const [busy, setBusy] = useState<null | 'pause' | 'run' | 'save'>(null)
  const [loaded, setLoaded] = useState<AgentSettingsResponse | null>(null)
  const [data, setData] = useState<Record<string, unknown>>({})
  const [loadError, setLoadError] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const r = await api.getSettings(agent.name)
      setLoaded(r)
      setData(r.data ?? {})
      setLoadError(null)
    } catch (e) {
      if ((e as { status?: number }).status !== 401) setLoadError((e as Error).message)
    }
  }, [agent.name])
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load()
  }, [load])

  const act = async (kind: 'pause' | 'run' | 'save', fn: () => Promise<void>) => {
    setBusy(kind)
    try {
      await fn()
    } catch (e) {
      if ((e as { status?: number }).status !== 401) toast((e as Error).message, 'error')
    } finally {
      setBusy(null)
    }
  }

  const dirty = loaded != null && JSON.stringify(loaded.data) !== JSON.stringify(data)
  const st = agent.status ?? {}
  const isLinkedIn = agent.name === 'linkedin'

  return (
    <section className="card" aria-label={`${agent.title} settings`}>
      <header className="card-head">
        <h2>{agent.title}</h2>
        {agent.paused ? <Pill tone="warn">Paused</Pill> : <Pill tone="ok">Active</Pill>}
      </header>

      <Toggle
        label="Active"
        description={agent.paused ? 'Scheduled runs are paused.' : 'Scheduled runs are enabled.'}
        checked={!agent.paused}
        disabled={busy === 'pause'}
        onChange={(on) =>
          void act('pause', async () => {
            await (on ? api.resume(agent.name) : api.pause(agent.name))
            await reloadAgents()
            toast(on ? `${agent.title} resumed.` : `${agent.title} paused.`)
          })
        }
      />
      <div className="row">
        <button
          type="button"
          className="btn"
          disabled={busy === 'run' || agent.paused}
          onClick={() =>
            void act('run', async () => {
              await api.runNow(agent.name)
              toast('Run started. Watch Activity for results.')
            })
          }
        >
          {busy === 'run' ? 'Starting…' : 'Run now'}
        </button>
        {agent.paused && <span className="hint">Resume to run.</span>}
      </div>

      {isLinkedIn && (
        <>
          <div className="subsection">
            <h3>LinkedIn feed access</h3>
            <p className="row status-row">
              {st.mcp_available === true ? <Pill tone="ok">Connected</Pill> : <Pill tone="failed">Unavailable</Pill>}
            </p>
            <p className="hint">
              {st.mcp_available === true
                ? 'Used for reading your LinkedIn feed.'
                : 'Used for reading your LinkedIn feed. Set LINKEDIN_MCP_DIR in hub/.env to enable the optional integration.'}
            </p>
          </div>
          <div className="subsection">
            <h3>Posting access (official LinkedIn API)</h3>
            <p className="row status-row">
              {st.connected ? <Pill tone="ok">Connected</Pill> : <Pill tone="failed">Not set up</Pill>}
              {st.connected && typeof st.days_left === 'number' && (
                <span className={st.days_left <= 7 ? 'form-error' : 'hint'}>
                  Token expires in {st.days_left} day{st.days_left === 1 ? '' : 's'}
                </span>
              )}
            </p>
            <p className="hint">Used to publish posts you approve.</p>
            <button type="button" className="btn" onClick={() => window.location.assign(linkedinOAuthUrl())}>
              {st.connected ? 'Reconnect LinkedIn account' : 'Set up posting access'}
            </button>
          </div>
        </>
      )}

      {agent.name === 'athena' && <CanvasTokenCard />}

      <div className="subsection">
        <h3>Behaviour</h3>
        {loadError && <ErrorNote message={loadError} onRetry={() => void load()} />}
        {!loaded && !loadError && <Loading />}
        {loaded && (
          <>
            <SchemaForm schema={loaded.schema} value={data} onChange={setData} />
            <div className="row end sticky-save">
              {dirty && (
                <button type="button" className="btn" disabled={busy === 'save'} onClick={() => setData(loaded.data)}>
                  Discard
                </button>
              )}
              <button
                type="button"
                className="btn btn-primary"
                disabled={!dirty || busy === 'save'}
                onClick={() =>
                  void act('save', async () => {
                    await api.putSettings(agent.name, data)
                    await load()
                    await reloadAgents()
                    toast('Settings saved.')
                  })
                }
              >
                {busy === 'save' ? 'Saving…' : 'Save'}
              </button>
            </div>
          </>
        )}
      </div>
    </section>
  )
}

function CanvasTokenCard() {
  const [info, setInfo] = useState<CanvasToken | null>(null)
  const [failed, setFailed] = useState(false)
  const load = useCallback(() => {
    api.canvasToken().then(
      (t) => {
        setInfo(t)
        setFailed(false)
      },
      () => setFailed(true),
    )
  }, [])
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    load()
  }, [load])
  const user = canvasUserName(info)
  const warn = !!info && (info.expired || info.renew_soon)
  return (
    <div className="subsection" aria-label="Canvas token">
      <h3>Canvas token</h3>
      <p className="row status-row">
        {!info ? (
          failed ? <Pill tone="muted">Unknown</Pill> : <Loading />
        ) : info.set && !info.expired ? (
          <Pill tone="ok">Connected</Pill>
        ) : info.expired ? (
          <Pill tone="failed">Expired</Pill>
        ) : (
          <Pill tone="failed">Not set up</Pill>
        )}
        {info && info.set && (
          <span className={warn ? 'form-error' : 'hint'}>
            {user ? `Connected as ${user}. ` : ''}
            {tokenStatus(info)}
          </span>
        )}
      </p>
      <CanvasTokenForm
        onSaved={(t) => {
          setInfo(t)
          load()
        }}
      />
    </div>
  )
}

function NotificationsCard() {
  const { toast } = useHub()
  const [state, setState] = useState<PushState | null>(null)
  const [busy, setBusy] = useState(false)
  useEffect(() => {
    void getPushState().then(setState)
  }, [])

  const enable = async () => {
    setBusy(true)
    try {
      await enablePush()
      setState(await getPushState())
      toast('Notifications enabled.')
    } catch (e) {
      toast((e as Error).message, 'error')
      setState(await getPushState())
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="card" aria-label="Notifications">
      <header className="card-head">
        <h2>Notifications</h2>
        {state === 'on' && <Pill tone="ok">On</Pill>}
      </header>
      {state === 'needs-install' && (
        <p className="hint">
          On iPhone, notifications only work after you add this app to your Home Screen: tap Share, then “Add to Home
          Screen”, and open Olympus from the new icon{isStandalone() ? '' : '.'} Then come back here to enable them.
        </p>
      )}
      {state === 'unsupported' && <p className="hint">This browser doesn't support push notifications.</p>}
      {state === 'denied' && (
        <p className="hint">Notifications are blocked. Re-enable them for Olympus in your device settings, then reload.</p>
      )}
      {state === 'off' && (
        <>
          <p className="hint">Get a push when a draft needs approval or an agent is paused.</p>
          <button type="button" className="btn btn-primary" disabled={busy} onClick={() => void enable()}>
            {busy ? 'Enabling…' : 'Enable notifications'}
          </button>
        </>
      )}
      {state === 'on' && <p className="hint">This device will get pushes for approvals and alerts.</p>}
      {state === null && <Loading />}
    </section>
  )
}
