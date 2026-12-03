import { useId, useState, type KeyboardEvent } from 'react'
import { CloseIcon } from './Icons'

interface Props {
  label: string
  value: string[]
  onChange: (next: string[]) => void
  placeholder?: string
  prefix?: string
  description?: string
}

export function ChipEditor({ label, value, onChange, placeholder, prefix = '', description }: Props) {
  const [draft, setDraft] = useState('')
  const id = useId()

  const add = (raw: string) => {
    const parts = raw
      .split(/[,\n]/)
      .map((s) => s.trim().replace(prefix ? new RegExp(`^${prefix}+`) : /^$/, ''))
      .filter(Boolean)
    if (!parts.length) return
    const next = [...value]
    for (const p of parts) if (!next.some((v) => v.toLowerCase() === p.toLowerCase())) next.push(p)
    onChange(next)
    setDraft('')
  }
  const onKey = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Enter' || e.key === ',') {
      e.preventDefault()
      add(draft)
    } else if (e.key === 'Backspace' && !draft && value.length) onChange(value.slice(0, -1))
  }

  return (
    <div className="field">
      <label className="label" htmlFor={id}>
        {label}
      </label>
      {description && <p className="hint">{description}</p>}
      {value.length > 0 && (
        <ul className="chips" aria-label={`${label} list`}>
          {value.map((v) => (
            <li key={v} className="chip">
              <span>
                {prefix}
                {v}
              </span>
              <button
                type="button"
                className="chip-x"
                aria-label={`Remove ${v}`}
                onClick={() => onChange(value.filter((x) => x !== v))}
              >
                <CloseIcon />
              </button>
            </li>
          ))}
        </ul>
      )}
      <div className="row">
        <input
          id={id}
          className="input"
          value={draft}
          placeholder={placeholder ?? 'Type and press Enter'}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={onKey}
          onBlur={() => add(draft)}
          autoCapitalize="none"
          autoCorrect="off"
          enterKeyHint="done"
        />
        <button type="button" className="btn" onClick={() => add(draft)} disabled={!draft.trim()}>
          Add
        </button>
      </div>
    </div>
  )
}
