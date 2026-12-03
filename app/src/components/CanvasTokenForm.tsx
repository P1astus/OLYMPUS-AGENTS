import { useState, type FormEvent } from 'react'
import { api, type CanvasToken } from '../api'
import { useHub } from '../context/Hub'

/** Password-type token field + Save. The token is sent once and never shown or kept. */
export function CanvasTokenForm({ onSaved, autoFocus }: { onSaved: (t: CanvasToken) => void; autoFocus?: boolean }) {
  const { toast } = useHub()
  const [token, setToken] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    const t = token.trim()
    if (!t || busy) return
    setBusy(true)
    setErr(null)
    try {
      const res = await api.saveCanvasToken(t)
      setToken('')
      toast('Canvas token saved.')
      onSaved(res)
    } catch (e2) {
      if ((e2 as { status?: number }).status !== 401) setErr((e2 as Error).message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <form className="token-form" onSubmit={(e) => void submit(e)}>
      <div className="token-row">
        <input
          className="input"
          type="password"
          value={token}
          onChange={(e) => {
            setToken(e.target.value)
            if (err) setErr(null)
          }}
          placeholder="Paste new token"
          aria-label="Canvas access token"
          aria-invalid={err ? true : undefined}
          aria-describedby={err ? 'token-err' : undefined}
          autoComplete="off"
          autoCapitalize="none"
          autoCorrect="off"
          spellCheck={false}
          autoFocus={autoFocus}
          enterKeyHint="done"
          disabled={busy}
        />
        <button type="submit" className="btn btn-primary" disabled={busy || !token.trim()}>
          {busy ? 'Checking…' : 'Save'}
        </button>
      </div>
      {err && (
        <p id="token-err" className="form-error" role="alert">
          {err}
        </p>
      )}
      <p className="hint">Canvas → Account → Settings → New access token</p>
    </form>
  )
}
