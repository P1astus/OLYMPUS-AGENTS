import { useState, type FormEvent } from 'react'
import { setPasscode, verifyPasscode } from '../api'

export function Login({ onSuccess, expired }: { onSuccess: () => void; expired: boolean }) {
  const [code, setCode] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(expired ? 'Passcode rejected. Enter it again.' : null)

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    if (!code.trim()) return
    setBusy(true)
    setError(null)
    try {
      if (await verifyPasscode(code.trim())) {
        setPasscode(code.trim())
        onSuccess()
      } else setError('Wrong passcode.')
    } catch (err) {
      setError((err as Error).message || 'Cannot reach the hub.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <main className="login">
      <form className="login-card" onSubmit={submit}>
        <img src="/icon.svg" alt="" width="64" height="64" className="login-logo" />
        <h1>Olympus</h1>
        <p className="hint">Enter your passcode to continue.</p>
        <label className="label" htmlFor="passcode">
          Passcode
        </label>
        <input
          id="passcode"
          className="input"
          type="password"
          autoComplete="current-password"
          autoFocus
          value={code}
          onChange={(e) => setCode(e.target.value)}
        />
        {error && (
          <p className="form-error" role="alert">
            {error}
          </p>
        )}
        <button type="submit" className="btn btn-primary btn-block" disabled={busy || !code.trim()}>
          {busy ? 'Checking…' : 'Unlock'}
        </button>
      </form>
    </main>
  )
}
