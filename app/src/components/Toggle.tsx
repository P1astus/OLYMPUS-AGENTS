import { useId } from 'react'

interface Props {
  label: string
  checked: boolean
  onChange: (v: boolean) => void
  description?: string
  disabled?: boolean
}

export function Toggle({ label, checked, onChange, description, disabled }: Props) {
  const id = useId()
  return (
    <div className="toggle-row">
      <div className="toggle-text">
        <label htmlFor={id} className="label">
          {label}
        </label>
        {description && <p className="hint">{description}</p>}
      </div>
      <input
        id={id}
        type="checkbox"
        role="switch"
        className="switch"
        checked={checked}
        disabled={disabled}
        onChange={(e) => onChange(e.target.checked)}
      />
    </div>
  )
}
