import { useHub } from '../context/Hub'
import { CloseIcon } from './Icons'

export function AlertBanners() {
  const { alerts, dismissAlert, agents } = useHub()
  const paused = (agents ?? []).filter((a) => a.paused)
  return (
    <div className="banners">
      {alerts.map((a) => (
        <div key={a.id} className="banner banner-alert" role="alert">
          <div>
            <strong>{a.title}</strong>
            <span>{a.message}</span>
          </div>
          <button type="button" className="icon-btn" aria-label="Dismiss alert" onClick={() => dismissAlert(a.id)}>
            <CloseIcon />
          </button>
        </div>
      ))}
      {paused.length > 0 && alerts.length === 0 && (
        <div className="banner banner-info" role="status">
          <div>
            <strong>Paused</strong>
            <span>{paused.map((p) => p.title).join(', ')} won't act until resumed (Settings).</span>
          </div>
        </div>
      )}
    </div>
  )
}

export function Toasts() {
  const { toasts } = useHub()
  return (
    <div className="toasts" aria-live="polite">
      {toasts.map((t) => (
        <div key={t.id} className={t.kind === 'error' ? 'toast toast-error' : 'toast'} role={t.kind === 'error' ? 'alert' : 'status'}>
          {t.text}
        </div>
      ))}
    </div>
  )
}
