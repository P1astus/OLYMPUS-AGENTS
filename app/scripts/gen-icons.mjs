// Generates the PWA icons (PNG + SVG) into public/. Run: node scripts/gen-icons.mjs
import { deflateSync, crc32 } from 'node:zlib'
import { mkdirSync, writeFileSync } from 'node:fs'

const OUT = new URL('../public/', import.meta.url)
mkdirSync(OUT, { recursive: true })

// Geometry in unit space, centre = (0,0), canvas = [-0.5, 0.5]
const CORE = 0.12
const NODE_R = 0.07
const NODE_D = 0.26
const LINK = 0.014
const nodes = [90, 210, 330].map((deg) => {
  const a = (deg * Math.PI) / 180
  return [Math.cos(a) * NODE_D, -Math.sin(a) * NODE_D]
})

function segDist(px, py, ax, ay, bx, by) {
  const dx = bx - ax, dy = by - ay
  const t = Math.max(0, Math.min(1, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
  return Math.hypot(px - (ax + t * dx), py - (ay + t * dy))
}

function glyph(x, y) {
  if (Math.hypot(x, y) < CORE) return true
  for (const [nx, ny] of nodes) {
    if (Math.hypot(x - nx, y - ny) < NODE_R) return true
    if (segDist(x, y, 0, 0, nx, ny) < LINK) return true
  }
  return false
}

const C1 = [99, 102, 241] // #6366f1
const C2 = [67, 56, 202] // #4338ca

function render(size, { rounded }) {
  const px = Buffer.alloc(size * size * 4)
  const SS = 4
  for (let j = 0; j < size; j++) {
    for (let i = 0; i < size; i++) {
      let r = 0, g = 0, b = 0, a = 0
      for (let sj = 0; sj < SS; sj++) {
        for (let si = 0; si < SS; si++) {
          const x = (i + (si + 0.5) / SS) / size - 0.5
          const y = (j + (sj + 0.5) / SS) / size - 0.5
          // rounded square mask (iOS-like radius 22%)
          let inside = true
          if (rounded) {
            const rad = 0.22, h = 0.5 - rad
            const qx = Math.max(Math.abs(x) - h, 0), qy = Math.max(Math.abs(y) - h, 0)
            inside = Math.hypot(qx, qy) <= rad
          }
          if (!inside) continue
          const t = Math.min(1, Math.max(0, (x + y) / 2 + 0.5))
          const white = glyph(x, y)
          r += white ? 255 : C1[0] + (C2[0] - C1[0]) * t
          g += white ? 255 : C1[1] + (C2[1] - C1[1]) * t
          b += white ? 255 : C1[2] + (C2[2] - C1[2]) * t
          a += 255
        }
      }
      const n = SS * SS
      const o = (j * size + i) * 4
      const cov = a / 255
      px[o] = cov ? Math.round(r / cov) : 0
      px[o + 1] = cov ? Math.round(g / cov) : 0
      px[o + 2] = cov ? Math.round(b / cov) : 0
      px[o + 3] = Math.round(a / n)
    }
  }
  return px
}

function png(size, rgba) {
  const raw = Buffer.alloc((size * 4 + 1) * size)
  for (let y = 0; y < size; y++) {
    raw[y * (size * 4 + 1)] = 0
    rgba.copy(raw, y * (size * 4 + 1) + 1, y * size * 4, (y + 1) * size * 4)
  }
  const chunk = (type, data) => {
    const len = Buffer.alloc(4); len.writeUInt32BE(data.length)
    const td = Buffer.concat([Buffer.from(type), data])
    const crc = Buffer.alloc(4); crc.writeUInt32BE(crc32(td) >>> 0)
    return Buffer.concat([len, td, crc])
  }
  const ihdr = Buffer.alloc(13)
  ihdr.writeUInt32BE(size, 0); ihdr.writeUInt32BE(size, 4)
  ihdr[8] = 8; ihdr[9] = 6
  return Buffer.concat([
    Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]),
    chunk('IHDR', ihdr),
    chunk('IDAT', deflateSync(raw, { level: 9 })),
    chunk('IEND', Buffer.alloc(0)),
  ])
}

const jobs = [
  ['pwa-192.png', 192, true],
  ['pwa-512.png', 512, true],
  ['maskable-512.png', 512, false],
  ['apple-touch-icon.png', 180, false],
]
for (const [name, size, rounded] of jobs) {
  writeFileSync(new URL(name, OUT), png(size, render(size, { rounded })))
  console.log('wrote', name)
}

const s = 512
const f = (n) => (n * s + s / 2).toFixed(1)
const links = nodes
  .map(([x, y]) => `<line x1="${f(0)}" y1="${f(0)}" x2="${f(x)}" y2="${f(y)}"/>`)
  .join('')
const circles = nodes.map(([x, y]) => `<circle cx="${f(x)}" cy="${f(y)}" r="${NODE_R * s}"/>`).join('')
writeFileSync(
  new URL('icon.svg', OUT),
  `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${s} ${s}"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#6366f1"/><stop offset="1" stop-color="#4338ca"/></linearGradient></defs><rect width="${s}" height="${s}" rx="${0.22 * s}" fill="url(#g)"/><g fill="#fff" stroke="#fff" stroke-width="${LINK * 2 * s}" stroke-linecap="round">${links}<circle cx="${f(0)}" cy="${f(0)}" r="${CORE * s}" stroke="none"/>${circles.replaceAll('<circle', '<circle stroke="none"')}</g></svg>\n`,
)
console.log('wrote icon.svg')
