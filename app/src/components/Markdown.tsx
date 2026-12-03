import { Fragment, type ReactNode } from 'react'
import { safeUrl } from '../util'

/**
 * Tiny, safe markdown renderer. Produces React elements only (no innerHTML).
 * Supports: **bold**, *italic*, `code`, [text](url), bare URLs, headings (# …),
 * bullet / numbered lists, paragraphs and single line breaks.
 */

const INLINE = /(\*\*[^*]+\*\*|`[^`]+`|\[[^\]]+\]\([^)\s]+\)|https?:\/\/[^\s<)]+|(?<![*\w])\*[^*\s][^*]*\*(?!\w))/g

function inline(text: string, keyBase: string): ReactNode[] {
  const out: ReactNode[] = []
  let last = 0
  let n = 0
  for (const m of text.matchAll(INLINE)) {
    const tok = m[0]
    const idx = m.index ?? 0
    if (idx > last) out.push(text.slice(last, idx))
    const key = `${keyBase}-${n++}`
    if (tok.startsWith('**')) out.push(<strong key={key}>{inline(tok.slice(2, -2), key)}</strong>)
    else if (tok.startsWith('`')) out.push(<code key={key}>{tok.slice(1, -1)}</code>)
    else if (tok.startsWith('[')) {
      const close = tok.indexOf('](')
      const label = tok.slice(1, close)
      const href = safeUrl(tok.slice(close + 2, -1))
      out.push(
        href ? (
          <a key={key} href={href} target="_blank" rel="noopener noreferrer">
            {label}
          </a>
        ) : (
          label
        ),
      )
    } else if (tok.startsWith('http')) {
      const trimmed = tok.replace(/[.,;:!?]+$/, '')
      const href = safeUrl(trimmed)
      out.push(
        href ? (
          <a key={key} href={href} target="_blank" rel="noopener noreferrer">
            {trimmed}
          </a>
        ) : (
          trimmed
        ),
      )
      if (trimmed.length < tok.length) out.push(tok.slice(trimmed.length))
    } else out.push(<em key={key}>{tok.slice(1, -1)}</em>)
    last = idx + tok.length
  }
  if (last < text.length) out.push(text.slice(last))
  return out
}

function lines(block: string[], key: string): ReactNode[] {
  return block.flatMap((l, i) => [i > 0 ? <br key={`${key}-br${i}`} /> : null, ...inline(l, `${key}-${i}`)])
}

type Block =
  | { t: 'p'; lines: string[] }
  | { t: 'h'; text: string }
  | { t: 'ul' | 'ol'; items: string[] }

function parse(src: string): Block[] {
  const blocks: Block[] = []
  let cur: Block | null = null
  const flush = () => {
    if (cur) blocks.push(cur)
    cur = null
  }
  for (const raw of src.replace(/\r\n/g, '\n').split('\n')) {
    const line = raw.trimEnd()
    const ul = /^\s*[-*•]\s+(.*)$/.exec(line)
    const ol = /^\s*\d+[.)]\s+(.*)$/.exec(line)
    const h = /^#{1,6}\s+(.*)$/.exec(line)
    if (!line.trim()) flush()
    else if (h) {
      flush()
      blocks.push({ t: 'h', text: h[1] })
    } else if (ul || ol) {
      const kind = ul ? 'ul' : 'ol'
      const item = (ul ?? ol)![1]
      if (cur && cur.t === kind) cur.items.push(item)
      else {
        flush()
        cur = { t: kind, items: [item] }
      }
    } else if (cur && cur.t === 'p') cur.lines.push(line)
    else {
      flush()
      cur = { t: 'p', lines: [line] }
    }
  }
  flush()
  return blocks
}

export function Markdown({ text }: { text: string }) {
  const blocks = parse(text)
  return (
    <div className="md">
      {blocks.map((b, i) => {
        const key = `b${i}`
        if (b.t === 'h')
          return (
            <p key={key} className="md-h">
              <strong>{inline(b.text, key)}</strong>
            </p>
          )
        if (b.t === 'p') return <p key={key}>{lines(b.lines, key)}</p>
        const Tag = b.t
        return (
          <Tag key={key}>
            {b.items.map((it, j) => (
              <Fragment key={j}>
                <li>{inline(it, `${key}-${j}`)}</li>
              </Fragment>
            ))}
          </Tag>
        )
      })}
    </div>
  )
}
