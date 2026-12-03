import { Fragment, useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent } from 'react'
import { Markdown } from '../components/Markdown'
import { OfferSet } from '../components/Offers'
import { SendIcon } from '../components/Icons'
import { ErrorNote, Loading } from '../components/Bits'
import { useChat } from '../context/Chat'
import { useHub } from '../context/Hub'
import { cx } from '../util'

const SUGGESTIONS: Array<{ label: string; text: string; fill?: boolean }> = [
  { label: 'Draft a post about…', text: 'Draft a post about ', fill: true },
  { label: 'What did you do today?', text: 'What did you do today?' },
  { label: 'Pause until tomorrow', text: 'Pause until tomorrow' },
]

const SUGGESTIONS_BY_AGENT: Record<string, typeof SUGGESTIONS> = {
  hermes: [
    { label: 'How is my watchlist?', text: 'How is my watchlist doing?' },
    { label: 'What moved overnight?', text: 'What moved overnight?' },
  ],
  athena: [
    { label: 'What is due this week?', text: 'What is due this week?' },
    { label: 'Plan my study time', text: 'Plan my study time today' },
  ],
  kairos: [
    { label: 'Cheapest flight to…', text: 'Cheapest one-way flight to ', fill: true },
    { label: 'Best price for…', text: 'Best total price for ', fill: true },
  ],
}
const HELLO: Record<string, string> = {
  hermes: 'Ask about your watchlist, what moved overnight, or a ticker.',
  athena: 'Ask what is due, what changed on Canvas, or how to plan your day.',
  kairos: 'Ask for a flight or a product and Kairos finds the lowest total price delivered to the Netherlands.',
}

export function Chat({ agentId, name }: { agentId: string; name: string }) {
  const { agents, agentsError, reloadAgents } = useHub()
  const chat = useChat()
  const agent = agentId
  const [draft, setDraft] = useState('')
  const logRef = useRef<HTMLDivElement>(null)
  const stick = useRef(true)
  const inputRef = useRef<HTMLTextAreaElement>(null)

  const thread = chat.thread(agent)
  const { loadHistory } = chat
  useEffect(() => {
    if (agent && !chat.thread(agent).loaded && !chat.thread(agent).loading && !chat.thread(agent).loadError) loadHistory(agent)
  })

  // auto-scroll while streaming unless the user scrolled up
  useLayoutEffect(() => {
    const el = logRef.current
    if (el && stick.current) el.scrollTop = el.scrollHeight
  }, [thread.msgs, thread.loaded])

  useLayoutEffect(() => {
    const el = inputRef.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, 140)}px`
  }, [draft])

  if (!agents) {
    return (
      <div className="screen">{agentsError ? <ErrorNote message={agentsError} onRetry={() => void reloadAgents()} /> : <Loading />}</div>
    )
  }
  const send = (text: string) => {
    const t = text.trim()
    if (!t || thread.sending) return
    stick.current = true
    chat.send(agent, t)
    setDraft('')
  }
  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
      e.preventDefault()
      send(draft)
    }
  }
  const title = name
  const suggestions = SUGGESTIONS_BY_AGENT[agent] ?? SUGGESTIONS

  return (
    <div className="chat">
      <div
        className="chat-log"
        ref={logRef}
        role="log"
        aria-live="polite"
        aria-relevant="additions text"
        aria-label={`Conversation with ${title}`}
        onScroll={(e) => {
          const el = e.currentTarget
          stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80
        }}
      >
        {thread.loading && !thread.loaded && <Loading label="Loading history…" />}
        {thread.loadError && <ErrorNote message={thread.loadError} onRetry={() => loadHistory(agent)} />}
        {thread.loaded && thread.msgs.length === 0 && (
          <p className="center-note">{HELLO[agent] ?? `Ask ${title} anything: what it did today, a post draft, or a change to its topics.`}</p>
        )}
        {thread.msgs.map((m) =>
          // while a status line is showing, it stands in for the empty "typing" bubble
          m.streaming && !m.text && thread.status ? null : (
          <Fragment key={m.id}>
          <div hidden={!!m.offers && !m.text && !m.streaming} className={cx('bubble', m.role === 'user' ? 'bubble-user' : 'bubble-bot', m.error && 'bubble-error')}>
            {m.role === 'user' ? (
              <p className="plain">{m.text}</p>
            ) : m.text ? (
              <Markdown text={m.text} />
            ) : m.streaming ? (
              <span className="typing" aria-label="Thinking">
                <i />
                <i />
                <i />
              </span>
            ) : m.offers ? null : (
              <p className="hint">No response.</p>
            )}
            {m.streaming && m.text && <span className="caret" aria-hidden="true" />}
          </div>
          {m.offers && (
            <div className="chat-offers">
              <OfferSet data={m.offers} />
            </div>
          )}
          </Fragment>
          ),
        )}
        {thread.sending && thread.status && (
          <div className="working" role="status" aria-live="polite">
            <span className="typing" aria-hidden="true">
              <i />
              <i />
              <i />
            </span>
            <span className="working-text" key={thread.status}>
              {thread.status}
            </span>
          </div>
        )}
      </div>

      <div className="composer">
        <div className="suggest" role="group" aria-label="Suggested prompts">
          {suggestions.map((s) => (
            <button
              key={s.label}
              type="button"
              className="chip chip-btn"
              disabled={!s.fill && thread.sending}
              onClick={() => {
                if (s.fill) {
                  setDraft(s.text)
                  inputRef.current?.focus()
                } else send(s.text)
              }}
            >
              {s.label}
            </button>
          ))}
        </div>
        <form
          className="composer-row"
          onSubmit={(e) => {
            e.preventDefault()
            send(draft)
          }}
        >
          <textarea
            ref={inputRef}
            className="input composer-input"
            rows={1}
            value={draft}
            placeholder={`Message ${title}`}
            aria-label="Message"
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={onKey}
          />
          <button type="submit" className="send-btn" aria-label="Send" disabled={!draft.trim() || thread.sending}>
            <SendIcon />
          </button>
        </form>
      </div>
    </div>
  )
}
