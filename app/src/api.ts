// Typed client for the Agent Hub backend (same-origin; Vite proxies /api in dev).

const PASS_KEY = 'hub.passcode'

export function getPasscode(): string | null {
  try {
    return localStorage.getItem(PASS_KEY)
  } catch {
    return null
  }
}
export function setPasscode(code: string): void {
  try {
    localStorage.setItem(PASS_KEY, code)
  } catch {
    /* storage unavailable */
  }
}
export function clearPasscode(): void {
  try {
    localStorage.removeItem(PASS_KEY)
  } catch {
    /* storage unavailable */
  }
}

export const UNAUTHORIZED_EVENT = 'hub:unauthorized'

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

/* ---------- models ---------- */

export interface Counter {
  today: number
  cap_today: number | null
  week: number
  cap_week: number | null
}
/** One rate-limit window of the owner's whole ChatGPT/Codex plan (not just this agent). */
export interface LlmLimitWindow {
  used_percent: number | null
  /** Unix seconds. */
  resets_at: number | null
  stale?: boolean
}
export interface LlmLimits {
  plan_type: string | null
  /** 5-hour window. */
  primary: LlmLimitWindow | null
  /** Weekly window. */
  secondary: LlmLimitWindow | null
  stale?: boolean
}
export interface LlmUsage {
  runs_7d?: number | null
  tokens_7d?: number | null
  input_7d?: number | null
  cached_7d?: number | null
  output_7d?: number | null
  limits: LlmLimits | null
  /** Usage percentages above which the agent pauses. */
  yield?: { '5h'?: number | null; weekly?: number | null } | null
}
export interface AgentLlm {
  provider: string
  model?: string | null
  /** Only present for the Codex provider. */
  usage?: LlmUsage | null
}
export interface AgentStatus {
  connected?: boolean
  days_left?: number | null
  llm?: AgentLlm | null
  [k: string]: unknown
}
export interface NextRun {
  at: string
  job: string
}
export interface Agent {
  name: string
  title: string
  paused: boolean
  counters: Record<string, Counter>
  next_runs: string[]
  next_runs_detail?: NextRun[]
  status: AgentStatus
}

export type ActionStatus = 'queued' | 'running' | 'done' | 'failed' | 'skipped'
export interface Action {
  id: number
  agent: string
  kind: string
  payload: Record<string, unknown>
  reason: string
  status: ActionStatus
  result: Record<string, unknown>
  error: string
  created_at: string
  executed_at: string | null
}

export type ApprovalStatus = 'pending' | 'approved' | 'rejected' | 'executed' | 'failed'
export interface Approval {
  id: number
  agent: string
  kind: string
  title: string
  payload: Record<string, unknown>
  payload_hash: string
  status: ApprovalStatus
  result: Record<string, unknown>
  created_at: string
  decided_at: string | null
}
/** Opportunity approval payload (all v2 fields optional; older cards lack them). */
export interface OpportunityPayload {
  opportunity_id?: number
  business?: {
    name?: string
    website?: string
    city?: string
    country?: string
    sector?: string
    about?: string
    profile?: string
    about_sources?: Array<{ title?: string; url?: string }>
    contact?: { type?: 'email' | 'form'; value?: string }
  }
  /** "website" for the local-business website idea; agent cards omit it. */
  kind?: 'agent' | 'website'
  website_gap?: { status?: 'none' | 'dead' | 'outdated'; checked_url?: string | null; evidence?: Array<{ claim?: string; source_title?: string; source_url?: string }> }
  demand?: { reviews?: number | null; review_source?: string | null; social?: Array<{ platform?: string; url?: string; last_post_at?: string | null }> }
  demo?: { preview_url?: string; screenshot_url?: string; pages?: string[]; built_at?: string }
  why?: string
  evidence?: Array<{ claim?: string; source_title?: string; source_url?: string }>
  offer?: {
    name?: string
    what?: string
    capabilities?: string[]
    one_liner?: string
    how_it_works?: string
    what_we_build?: string[]
    what_they_give?: string[]
    setup_days?: number
    before_after?: { today?: string; with_us?: string }
    steps_detailed?: Array<{ title?: string; what_happens?: string; owner_hours?: number; when?: string }>
    payment?: { setup_fee_eur?: number | null; monthly_eur?: number | null; what_they_get?: string }
    addon?: { name?: string; monthly_eur?: number | null; one_liner?: string } | null
    terms?: Array<{ term?: string; meaning?: string }>
  }
  plan?: Array<{ step?: string; owner_hours?: number; when?: string }>
  risks?: string[]
  earnings?: Record<string, number | string | null>
  draft?: {
    language?: string
    subject?: string
    body?: string
    channel?: 'email' | 'form'
    translation_en?: { subject?: string; body?: string } | null
  }
  compliance_note?: string
  mailto?: string | null
}
export type OpportunityOutcome ='replied' | 'interested' | 'proposal_sent' | 'verbal_yes' | 'paid' | 'no_reply' | 'declined'
export type OdysseusMode = 'deep' | 'normal'
export interface OdysseusRunStats {
  passes?: number
  sources_read?: number
  sources_kept?: number
  primary_sources?: number
  companies_deep_dived?: number
  ideas_challenged?: number
  ideas_dropped_by_critic?: number
  cards_created?: number
  minutes?: number
}
export interface OdysseusRun {
  id: number | string
  mode?: OdysseusMode | string
  trigger?: 'manual' | 'schedule' | string
  status?: 'running' | 'done' | 'paused' | 'failed' | string
  started_at?: string
  finished_at?: string | null
  current_step?: string | null
  steps?: Array<{ at?: string; text?: string }>
  stats?: OdysseusRunStats
  note?: string | null
}
/** Self-built code change awaiting approval (kind "code_merge"). All fields optional. */
export interface CodeMergeFile {
  path?: string
  added?: number
  removed?: number
  outside_own_folder?: boolean
}
export interface CodeMergePayload {
  build_id?: number | string
  title?: string
  why?: string
  what_changed?: string[]
  branch?: string
  files?: CodeMergeFile[]
  outside_own_folder?: boolean
  tests?: { passed?: boolean; summary?: string }
  diff_stat?: string
  diff?: string
  diff_truncated?: boolean
  built_at?: string
}
export type OdysseusBuildStatus = 'building' | 'waiting_for_you' | 'merged' | 'rejected' | 'failed'
export interface OdysseusBuild {
  build_id: number | string
  title?: string
  status?: OdysseusBuildStatus | string
  reason?: string | null
  started_at?: string
  finished_at?: string | null
  approval_id?: number | null
  commit?: string | null
}
export type OdysseusHistoryType = 'all' | 'ideas' | 'cards' | 'outcomes' | 'learning'
export interface OdysseusHistoryItem {
  at: string
  type: string
  title: string
  detail?: string | null
  status?: string | null
  idea_id?: number | null
  opportunity_id?: number | null
  links?: Array<{ title?: string; url?: string }> | null
}

export interface OpportunityRow {
  opportunity_id: number
  approval_id?: number | null
  status: string
  business?: { name?: string; city?: string; country?: string } | null
  offer?: { name?: string } | null
  earnings?: { expected_value_eur_12m?: number | null; setup_fee_eur?: number | null; monthly_eur?: number | null; probability?: number | null; chance_source?: string | null; calibration_n?: number | null } | null
  sent_at?: string | null
  outcomes?: Array<{ outcome: string; at?: string | null }> | null
}
export interface OutcomeResult {
  ok?: boolean
  milestone?: string | null
  income_recorded?: number | null
}
export interface PostPayload {
  text: string
  hashtags: string[]
}
export interface ChatTurn {
  role: 'user' | 'assistant'
  text: string
}
export interface JsonSchema {
  type?: string | string[]
  title?: string
  description?: string
  properties?: Record<string, JsonSchema>
  items?: JsonSchema
  anyOf?: JsonSchema[]
  enum?: unknown[]
  default?: unknown
  minimum?: number
  maximum?: number
  maxLength?: number
  format?: string
}
/* ---------- briefs (loosely typed: render defensively) ---------- */

export interface BriefSource {
  title?: string
  url?: string
}
export interface Brief {
  id: number
  agent: string
  kind?: string
  title?: string
  summary?: string
  body?: string
  data?: Record<string, unknown> | null
  sources?: BriefSource[] | null
  created_at: string
  read_at?: string | null
}
export interface Quote {
  ticker: string
  name?: string | null
  last?: number | null
  previous_close?: number | null
  change_pct?: number | null
  currency?: string | null
  pre_market?: number | null
  post_market?: number | null
  pre_market_change_pct?: number | null
}
export interface QuoteSnapshot {
  as_of?: string
  futures?: Quote[]
  watchlist?: Quote[]
  earnings?: Array<{ ticker?: string; date?: string }>
  filings?: Array<{ ticker?: string; form?: string; date?: string; url?: string }>
}
export interface CanvasToken {
  set?: boolean
  source?: string | null
  saved_at?: string | null
  expires_on?: string | null
  days_left?: number | null
  renew_soon?: boolean
  expired?: boolean
  canvas_user?: string | { name?: string; short_name?: string } | null
}

export interface OfferCost {
  item_eur?: number | null
  shipping_eur?: number | null
  vat_eur?: number | null
  duty_eur?: number | null
  fees_eur?: number | null
  total_eur?: number | null
  estimates?: string[] | null
}
export interface FlightLayover {
  airport: string
  minutes: number
}

export interface Offer {
  kind?: string
  verified?: boolean
  read_at?: string | null
  url?: string | null
  /* flights */
  airline?: string
  route?: string
  depart_at?: string | null
  fare_eur?: number | null
  bag_fee_eur_est?: number | null
  bag_note?: string | null
  total_eur?: number | null
  stops?: number
  layovers?: FlightLayover[]
  duration_min?: number | null
  return_at?: string | null
  return_stops?: number
  return_layovers?: FlightLayover[]
  return_duration_min?: number | null
  return_url?: string | null
  source?: string | null
  outbound_source?: string | null
  return_source?: string | null
  price_note?: string | null
  airport?: { iata?: string; name?: string; minutes?: number | null; mode?: string | null } | null
  airport_travel_estimate?: boolean
  saving_eur?: number | null
  /* products */
  shop?: string
  title?: string
  condition?: string | null
  seller?: string | null
  price?: number | null
  currency?: string | null
  price_eur?: number | null
  to_nl?: OfferCost | null
  to_nl_reason?: string | null
  to_pl?: OfferCost | null
  to_pl_reason?: string | null
  returns?: string | null
  scam_flags?: string[] | null
}
export interface Unverified {
  shop?: string
  airline?: string
  route?: string
  direction?: string
  url?: string | null
  reason?: string
  no_route?: boolean
}
export interface OffersPayload {
  request?: { category?: string; query?: string } | null
  offers?: Offer[]
  offer_groups?: Record<string, number[]>
  unverified?: Unverified[]
  alternatives?: Offer[]
  fx?: { date?: string } | null
}

export interface AgentSettingsResponse {
  schema: JsonSchema
  data: Record<string, unknown>
}

/* ---------- transport ---------- */

function errorMessage(status: number, text: string): string {
  try {
    const j = JSON.parse(text) as { detail?: unknown; message?: unknown }
    const d = j.detail ?? j.message
    if (typeof d === 'string') return d
    if (Array.isArray(d)) {
      return d
        .map((x: { msg?: string; loc?: unknown[] }) =>
          x.loc ? `${x.loc.filter((p) => p !== 'body').join('.')}: ${x.msg}` : (x.msg ?? JSON.stringify(x)),
        )
        .join('; ')
    }
  } catch {
    /* not json */
  }
  return text.trim().slice(0, 200) || `Request failed (${status})`
}

function authHeaders(extra?: Record<string, string>): Record<string, string> {
  const code = getPasscode()
  return { ...(code ? { Authorization: `Bearer ${code}` } : {}), ...extra }
}

function handle401(): never {
  clearPasscode()
  window.dispatchEvent(new Event(UNAUTHORIZED_EVENT))
  throw new ApiError(401, 'Unauthorized')
}

async function request<T>(
  path: string,
  opts: { method?: string; body?: unknown; signal?: AbortSignal } = {},
): Promise<T> {
  let res: Response
  try {
    res = await fetch(path, {
      method: opts.method ?? 'GET',
      headers: authHeaders(opts.body !== undefined ? { 'Content-Type': 'application/json' } : undefined),
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
      signal: opts.signal,
    })
  } catch (e) {
    if ((e as Error).name === 'AbortError') throw e
    throw new ApiError(0, 'Cannot reach the hub. Check your connection.')
  }
  if (res.status === 401) handle401()
  if (!res.ok) throw new ApiError(res.status, errorMessage(res.status, await res.text()))
  if (res.status === 204) return undefined as T
  const text = await res.text()
  return (text ? JSON.parse(text) : undefined) as T
}

/** Authenticated GET for binary/HTML resources an <img> or link can't fetch itself. Throws ApiError on failure. */
export async function authedFetch(path: string, signal?: AbortSignal): Promise<Response> {
  let res: Response
  try {
    res = await fetch(path, { headers: authHeaders(), signal })
  } catch (e) {
    if ((e as Error).name === 'AbortError') throw e
    throw new ApiError(0, 'Cannot reach the hub. Check your connection.')
  }
  if (res.status === 401) handle401()
  if (!res.ok) throw new ApiError(res.status, `Request failed (${res.status})`)
  return res
}

/** True when the hub recognises this device's Tailscale login (no passcode needed). */
export async function checkTailscaleTrust(): Promise<boolean> {
  try {
    const res = await fetch('/api/whoami')
    if (!res.ok) return false
    const data = (await res.json()) as { trusted?: boolean }
    return data.trusted === true
  } catch {
    return false
  }
}

/** Checks a passcode without touching stored state. */
export async function verifyPasscode(code: string): Promise<boolean> {
  const res = await fetch('/api/agents', { headers: { Authorization: `Bearer ${code}` } })
  if (res.status === 401) return false
  if (!res.ok) throw new ApiError(res.status, errorMessage(res.status, await res.text()))
  return true
}

/* ---------- endpoints ---------- */

const q = (params: Record<string, string | number | undefined>) => {
  const s = new URLSearchParams()
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== '') s.set(k, String(v))
  const str = s.toString()
  return str ? `?${str}` : ''
}

export const api = {
  health: () => request<{ ok: boolean; dry_run?: boolean }>('/api/health'),
  agents: (signal?: AbortSignal) => request<Agent[]>('/api/agents', { signal }),
  pause: (name: string) => request<{ ok: boolean }>(`/api/agents/${encodeURIComponent(name)}/pause`, { method: 'POST' }),
  resume: (name: string) =>
    request<{ ok: boolean }>(`/api/agents/${encodeURIComponent(name)}/resume`, { method: 'POST' }),
  runNow: (name: string) =>
    request<{ ok: boolean }>(`/api/agents/${encodeURIComponent(name)}/run-now`, { method: 'POST' }),
  getSettings: (name: string) =>
    request<AgentSettingsResponse>(`/api/agents/${encodeURIComponent(name)}/settings`),
  putSettings: (name: string, data: Record<string, unknown>) =>
    request<unknown>(`/api/agents/${encodeURIComponent(name)}/settings`, { method: 'PUT', body: data }),

  briefs: (p: { agent?: string; limit?: number }, signal?: AbortSignal) =>
    request<Brief[]>(`/api/briefs${q(p)}`, { signal }),
  markBriefRead: (id: number) => request<Brief>(`/api/briefs/${id}/read`, { method: 'POST' }),
  hermesQuotes: (signal?: AbortSignal) => request<QuoteSnapshot>('/api/hermes/quotes', { signal }),
  canvasToken: () => request<CanvasToken>('/api/athena/canvas-token'),
  saveCanvasToken: (token: string, expires_on?: string) =>
    request<CanvasToken>('/api/athena/canvas-token', {
      method: 'PUT',
      body: expires_on ? { token, expires_on } : { token },
    }),

  chatHistory: (agent: string) => request<ChatTurn[]>(`/api/chat/history${q({ agent })}`),

  approvals: (status: ApprovalStatus = 'pending') => request<Approval[]>(`/api/approvals${q({ status })}`),
  decide: (
    id: number,
    body: {
      decision: 'approve' | 'reject' | 'edit'
      payload?: Record<string, unknown>
      instruction?: string
      payload_hash?: string
    },
  ) => request<Approval>(`/api/approvals/${id}`, { method: 'POST', body }),

  opportunities: (status: 'sent' | 'pending' | 'all' = 'all') =>
    request<OpportunityRow[]>(`/api/odysseus/opportunities${q({ status })}`),
  odysseusHistory: (type: OdysseusHistoryType = 'all', before?: string, limit = 30) =>
    request<OdysseusHistoryItem[]>(`/api/odysseus/history${q({ type, limit, before })}`),
  odysseusRun: (mode: OdysseusMode) =>
    request<{ run_id?: number | string }>('/api/odysseus/run', { method: 'POST', body: { mode } }),
  /** Approve merges and restarts later; 409/422 carry a plain-English detail. */
  approveMerge: (id: number) =>
    request<{ merged?: boolean; commit?: string }>(`/api/approvals/${id}`, { method: 'POST', body: { decision: 'approve' } }),
  rejectMerge: (id: number, reason?: string) =>
    request<Approval>(`/api/approvals/${id}`, {
      method: 'POST',
      body: reason ? { decision: 'reject', payload: { reason } } : { decision: 'reject' },
    }),
  odysseusBuilds: (limit = 10) => request<OdysseusBuild[]>(`/api/odysseus/builds${q({ limit })}`),
  odysseusRuns: (limit = 10) => request<OdysseusRun[]>(`/api/odysseus/runs${q({ limit })}`),
  opportunityOutcome: (id: number, body: { outcome: OpportunityOutcome; amount_eur?: number; note?: string }) =>
    request<OutcomeResult>(`/api/odysseus/opportunities/${id}/outcome`, { method: 'POST', body }),

  activity: (p: { agent?: string; limit?: number; before_id?: number }, signal?: AbortSignal) =>
    request<Action[]>(`/api/activity${q(p)}`, { signal }),

  vapidKey: () => request<{ key?: string; public_key?: string; publicKey?: string } | string>(
    '/api/push/vapid-public-key',
  ),
  pushSubscribe: (sub: unknown) => request<unknown>('/api/push/subscribe', { method: 'POST', body: sub }),
}

export function eventsUrl(): string {
  return `/api/events?token=${encodeURIComponent(getPasscode() ?? '')}`
}
export function linkedinOAuthUrl(): string {
  return `/api/linkedin/oauth/start?token=${encodeURIComponent(getPasscode() ?? '')}`
}

/* ---------- chat streaming (SSE over fetch) ---------- */

export interface ChatHandlers {
  onDelta(text: string): void
  /** Transient progress text ("Reading your feed…") while the agent works. */
  onStatus?(text: string): void
  /** Kairos: structured offers to render as cards. */
  onOffers?(payload: OffersPayload): void
  onDone(fullText: string): void
  onError(message: string): void
  /** The stream dropped (e.g. the app went to the background); the hub keeps working. */
  onLost?(): void
}

export async function streamChat(
  agent: string,
  message: string,
  h: ChatHandlers,
  signal?: AbortSignal,
  chatId?: string,
): Promise<void> {
  let res: Response
  try {
    res = await fetch('/api/chat', {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json', Accept: 'text/event-stream' }),
      body: JSON.stringify(chatId ? { agent, message, chat_id: chatId } : { agent, message }),
      signal,
    })
  } catch (e) {
    if ((e as Error).name === 'AbortError') return
    h.onError('Cannot reach the hub. Check your connection.')
    return
  }
  if (res.status === 401) handle401()
  if (!res.ok || !res.body) {
    h.onError(errorMessage(res.status, await res.text().catch(() => '')))
    return
  }

  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buf = ''
  let acc = ''
  let finished = false

  const dispatch = (block: string) => {
    let event = 'message'
    const data: string[] = []
    for (const line of block.split('\n')) {
      if (line.startsWith(':')) continue
      if (line.startsWith('event:')) event = line.slice(6).trim()
      else if (line.startsWith('data:')) data.push(line.slice(5).replace(/^ /, ''))
    }
    if (!data.length) return
    let parsed: { text?: string; message?: string } & OffersPayload = {}
    try {
      parsed = JSON.parse(data.join('\n')) as typeof parsed
    } catch {
      parsed = { text: data.join('\n'), message: data.join('\n') }
    }
    if (event === 'delta') {
      const t = parsed.text ?? ''
      acc += t
      h.onDelta(t)
    } else if (event === 'status') {
      const t = (parsed.text ?? '').trim()
      if (t) h.onStatus?.(t)
    } else if (event === 'offers') {
      h.onOffers?.(parsed)
    } else if (event === 'done') {
      finished = true
      h.onDone(parsed.text ?? acc)
    } else if (event === 'error') {
      finished = true
      h.onError(parsed.message ?? 'Something went wrong.')
    }
  }

  try {
    for (;;) {
      const { value, done } = await reader.read()
      if (done) break
      buf += decoder.decode(value, { stream: true }).replace(/\r\n/g, '\n')
      let i: number
      while ((i = buf.indexOf('\n\n')) !== -1) {
        dispatch(buf.slice(0, i))
        buf = buf.slice(i + 2)
      }
    }
    if (buf.trim()) dispatch(buf)
  } catch (e) {
    if ((e as Error).name === 'AbortError') return
    if (!finished) {
      if (h.onLost) h.onLost()
      else h.onError('Connection lost while streaming.')
    }
    return
  }
  if (!finished) h.onDone(acc)
}

/* ---------- helpers for loosely-typed payloads ---------- */

export function postPayload(a: Approval): PostPayload {
  const text = typeof a.payload.text === 'string' ? a.payload.text : ''
  const tags = Array.isArray(a.payload.hashtags) ? a.payload.hashtags.filter((t): t is string => typeof t === 'string') : []
  return { text, hashtags: tags }
}
