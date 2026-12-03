import { useEffect, useId, useState } from 'react'
import type { JsonSchema } from '../api'
import { ChipEditor } from './ChipEditor'
import { Toggle } from './Toggle'

type Data = Record<string, unknown>

function kindOf(s: JsonSchema): string | undefined {
  const pick = (t?: string | string[]) => (Array.isArray(t) ? t.find((x) => x !== 'null') : t)
  if (s.anyOf) {
    const inner = s.anyOf.find((x) => pick(x.type) !== 'null')
    return inner ? kindOf({ ...inner, title: s.title, description: s.description }) : undefined
  }
  return pick(s.type)
}
function inner(s: JsonSchema): JsonSchema {
  return s.anyOf ? { ...(s.anyOf.find((x) => x.type !== 'null') ?? s), title: s.title, description: s.description } : s
}

const LONG_KEYS = /persona|people|prompt|instruction|bio|description|notes?$/i

export function SchemaForm({ schema, value, onChange }: { schema: JsonSchema; value: Data; onChange: (v: Data) => void }) {
  const props = schema.properties ?? {}
  const set = (k: string, v: unknown) => onChange({ ...value, [k]: v })
  return (
    <div className="schema-form">
      {Object.entries(props).map(([key, raw]) => {
        const s = inner(raw)
        const kind = kindOf(raw)
        const label = raw.title ?? s.title ?? key.replace(/_/g, ' ').replace(/^\w/, (c) => c.toUpperCase())
        const desc = raw.description ?? s.description
        const v = value[key] ?? raw.default
        if (kind === 'boolean') return <Toggle key={key} label={label} description={desc} checked={!!v} onChange={(b) => set(key, b)} />
        if (kind === 'array' && kindOf(s.items ?? {}) === 'string')
          return <ChipEditor key={key} label={label} description={desc} value={Array.isArray(v) ? (v as string[]) : []} onChange={(a) => set(key, a)} />
        if (kind === 'integer' || kind === 'number')
          return (
            <NumberField key={key} label={label} description={desc} value={typeof v === 'number' ? v : null} integer={kind === 'integer'} min={s.minimum} max={s.maximum} onChange={(n) => set(key, n)} />
          )
        if (kind === 'string') {
          if (s.enum)
            return (
              <SelectField key={key} label={label} description={desc} value={String(v ?? '')} options={s.enum.map(String)} onChange={(x) => set(key, x)} />
            )
          const text = typeof v === 'string' ? v : ''
          const long = s.format === 'textarea' || (s.maxLength ?? 0) > 120 || LONG_KEYS.test(key) || text.length > 80 || text.includes('\n')
          return <TextField key={key} label={label} description={desc} value={text} long={long} onChange={(x) => set(key, x)} />
        }
        return null
      })}
    </div>
  )
}

function TextField({ label, description, value, long, onChange }: { label: string; description?: string; value: string; long: boolean; onChange: (v: string) => void }) {
  const id = useId()
  return (
    <div className="field">
      <label className="label" htmlFor={id}>
        {label}
      </label>
      {description && <p className="hint">{description}</p>}
      {long ? (
        <textarea id={id} className="input" rows={5} value={value} onChange={(e) => onChange(e.target.value)} />
      ) : (
        <input id={id} className="input" value={value} onChange={(e) => onChange(e.target.value)} />
      )}
    </div>
  )
}

function SelectField({ label, description, value, options, onChange }: { label: string; description?: string; value: string; options: string[]; onChange: (v: string) => void }) {
  const id = useId()
  return (
    <div className="field">
      <label className="label" htmlFor={id}>
        {label}
      </label>
      {description && <p className="hint">{description}</p>}
      <select id={id} className="select" value={value} onChange={(e) => onChange(e.target.value)}>
        {options.map((o) => (
          <option key={o}>{o}</option>
        ))}
      </select>
    </div>
  )
}

function NumberField({ label, description, value, integer, min, max, onChange }: { label: string; description?: string; value: number | null; integer: boolean; min?: number; max?: number; onChange: (v: number) => void }) {
  const id = useId()
  const [text, setText] = useState(value == null ? '' : String(value))
  useEffect(() => {
    // follow external changes (e.g. reload after save) without clobbering mid-typing
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setText((cur) => (value != null && Number(cur) === value ? cur : value == null ? '' : String(value)))
  }, [value])
  const num = Number(text)
  const invalid = text !== '' && (Number.isNaN(num) || (integer && !Number.isInteger(num)) || (min != null && num < min) || (max != null && num > max))
  return (
    <div className="field">
      <label className="label" htmlFor={id}>
        {label}
      </label>
      {description && <p className="hint">{description}</p>}
      <input
        id={id}
        className="input input-num"
        type="number"
        inputMode={integer ? 'numeric' : 'decimal'}
        step={integer ? 1 : 'any'}
        min={min}
        max={max}
        value={text}
        aria-invalid={invalid}
        onChange={(e) => {
          setText(e.target.value)
          const n = Number(e.target.value)
          if (e.target.value !== '' && !Number.isNaN(n)) onChange(n)
        }}
      />
    </div>
  )
}
