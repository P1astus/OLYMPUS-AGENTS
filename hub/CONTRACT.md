# Hub build contract

Every module builds against these interfaces. Existing, final files: `src/hub/config.py`, `src/hub/core/db.py`, `src/hub/core/plugin.py`. Don't change their public names. You may add fields, but say so in your report.

Python 3.13, run with `uv run`. Tests: `uv run pytest` (pytest-asyncio, `asyncio_mode = "auto"`). Use `hub.core.db.get_engine("sqlite://")` for an in-memory DB in tests.

## LLM providers

- `LLM_PROVIDER=codex` is the default. Run `codex login` with ChatGPT under the hub's OS account. The hub invokes the CLI with structured output, a read-only sandbox, and an explicit LinkedIn MCP read allowlist where applicable. Configure the binary, model, reasoning efforts, and timeout in `hub/.env`.
- Scheduled Codex work yields at `CODEX_YIELD_5H_PERCENT` (80 by default) or `CODEX_YIELD_WEEKLY_PERCENT` (90 by default) to protect the owner's own usage. Windows are evaluated independently. Owner chat still runs at `CODEX_LIGHT_EFFORT` when a threshold is reached.
- `LLM_PROVIDER=openai` uses the Agents SDK Responses API with `OPENAI_API_KEY`. `LLM_PROVIDER=gemini` uses the Agents SDK with Gemini's OpenAI-compatible endpoint and `GEMINI_API_KEY`.
- `Plugin.chat(message)` returns an async iterator of `(event, data)` tuples. The base implementation streams `Plugin.chat_agent()` with the per-agent Agents SDK SQLiteSession in `data_dir/chat.db`. Codex chat emits progress and a final reply, resumes the per-agent Codex thread, and saves the transcript in hub SQLite.
- `CodexRun` records each CLI attempt by agent and label with its thread ID, input, cached-input and output tokens, subscription usage percentages and reset epochs, plan type, success or error, duration, and creation time. `ChatMessage` stores each Codex transcript entry by agent, role, text, and creation time. `CodexChatThread` stores the latest resumable thread ID per agent.

## Core modules

### `hub/core/guard.py`
```python
@dataclass
class Verdict: allowed: bool; reason: str = ""; wait_s: float = 0.0
class Guard:
    def __init__(self, now: Callable[[], datetime] = utcnow, rng: random.Random | None = None): ...
    def check(self, plugin: Plugin, action: Action) -> Verdict
        # refuses: plugin paused (AgentSetting.paused), kind without RateLimit,
        # daily cap (with ramp), weekly cap, existing DedupeKey,
        # global kill switch tripped. Counts Action rows with status done for (agent, kind).
    def next_gap_s(self, plugin: Plugin, kind: str) -> float   # random in [min_gap_s, max_gap_s]
    def record_done(self, plugin: Plugin, action: Action) -> None  # writes DedupeKey
    def trip(self, agent: str, reason: str) -> None   # pauses the agent (AgentSetting.paused=True) + notify
    def counters(self, plugin: Plugin) -> dict[str, dict]  # kind -> {"today": n, "cap_today": c, "week": n, "cap_week": c}
```

### `hub/core/executor.py`
```python
class Executor:
    def __init__(self, guard: Guard, notifier: Notifier, dry_run: bool, sleep=asyncio.sleep): ...
    async def run_queue(self, plugin: Plugin, max_actions: int | None = None) -> dict   # summary {"done":n,"skipped":n,"failed":n}
        # pops queued Actions for plugin, oldest first; guard.check; sleeps guard.next_gap_s between executions;
        # dry_run -> status skipped, result {"dry_run": True}; on ThrottledError -> guard.trip and stop.
    async def run_approval(self, plugin: Plugin, approval: Approval) -> Approval
```
`class ThrottledError(Exception)` lives in `hub/core/executor.py`. Plug-ins raise it when LinkedIn refuses with 429/999 or there are restriction signs.

### `hub/core/scheduler.py`
```python
def plan_day(job: ScheduledJob, day: date, tz: ZoneInfo, start_hour: int, end_hour: int, rng: random.Random) -> list[datetime]  # UTC, sorted, >=40 min apart
class Scheduler:
    def __init__(self, registry, settings, rng=None, now=utcnow): ...
    def ensure_planned(self) -> None      # plans today (remaining) + tomorrow into ScheduledRun if missing
    async def tick(self) -> None          # runs due ScheduledRun rows (status planned, run_at<=now), marks done/failed/missed(>2h late)
    async def run_forever(self, interval_s: float = 60) -> None
    def upcoming(self, agent: str | None = None, limit: int = 10) -> list[ScheduledRun]
```

### `hub/core/notify.py`
```python
class Notifier:
    async def push(self, title: str, body: str, url: str = "/") -> None  # Web Push to all PushSubscription rows; no-op if VAPID keys unset; drops 404/410 subs
    events: asyncio.Queue-based fan-out for SSE: def publish(self, event: str, data: dict) / async def subscribe() -> AsyncIterator[tuple[str, dict]]
notifier = Notifier()   # module singleton
```

## LinkedIn plugin

Momus drafts LinkedIn posts for your approval. It never comments or connects automatically.

- Configure `LINKEDIN_MCP_DIR` to enable feed reading through a separate checkout of the optional upstream server. Olympus exposes only its read tools. [LinkedIn MCP server](https://github.com/stickerdaniel/linkedin-mcp-server)
- `LinkedInSettings` stores persona, topics, banned topics, and the weekly target for scheduled drafts.
- The post writer saves a pending `post` approval with a title, text, and hashtags.
- The approval endpoint uses the official LinkedIn API to publish an approved draft when dry run is disabled.
- Chat can propose settings changes, pause/resume and new drafts; each is returned as a proposal the owner confirms, never applied directly.

## HTTP API — `hub/api.py`, app factory `create_app()`; `hub/__main__.py` runs uvicorn
Every `/api/*` needs either a trusted Tailscale identity or `Authorization: Bearer <APP_PASSCODE>`. SSE takes `?token=` because EventSource can't set headers.

- **Tailscale identity:** `Tailscale-User-Login` is trusted only on a loopback request (from `tailscale serve`) whose `Host` matches `PUBLIC_BASE_URL`, or ends in `.ts.net` when that is unset. The login must be listed in `TRUSTED_TAILSCALE_LOGINS`.
- **Passcode:** passcode login is refused with 403 while `APP_PASSCODE` is empty or `change-me`.
- **Browser protections:** unsafe methods under `/api/` are rejected with 403 when `Sec-Fetch-Site: cross-site` or when `Origin` doesn't match `Host`. Every response sends `Content-Security-Policy: frame-ancestors 'none'` and `X-Frame-Options: DENY`.
- **Outbound fetches** to arbitrary sites go through `hub/core/public_http.py`, which resolves the host and refuses loopback, private and link-local addresses on every redirect hop (at most 5).

| Method | Path | Body / Response |
|---|---|---|
| GET | `/api/health` | `{ok, dry_run}` (no auth) |
| GET | `/api/agents` | `[{name, title, paused, counters, next_runs:[iso], next_runs_detail:[{at:iso, job}], status:{}}]` |
| POST | `/api/agents/{name}/pause` · `/resume` · `/run-now` | `{ok}` (run-now runs the plug-in's first job in the background) |
| GET/PUT | `/api/agents/{name}/settings` | `{schema: <json schema>, data: {...}}` / PUT body = data |
| POST | `/api/chat` | `{agent, message}` → SSE events `status {text}` (transient progress), `delta {text}` (SDK text chunks), `done {text}` (full reply), or `error {message}` |
| GET | `/api/chat/history?agent=` | `[{role, text}]` in chronological order for the selected provider |
| GET | `/api/approvals?status=pending` | `[Approval]` |
| POST | `/api/approvals/{id}` | `{decision: "approve"\|"reject"\|"edit", payload?: {...}, instruction?: str, payload_hash?: str}`; edit with instruction → plug-in rewrites via chat agent, returns new Approval. Every serialized Approval carries `payload_hash` (SHA-256 of the canonical payload JSON); approving a publishing kind requires the hash of the reviewed payload, else 409. A `code_merge` whose diff is marked `diff_truncated` cannot be approved. |
| GET | `/api/activity?agent=&limit=50&before_id=` | `[Action]` newest first |
| GET | `/api/events?token=` | SSE: `action`, `approval`, `run`, `alert` events from notifier |
| GET | `/api/push/vapid-public-key` · POST `/api/push/subscribe` | web push |
| GET | `/api/linkedin/oauth/start` → 302 to LinkedIn; GET `/api/linkedin/oauth/callback` (no bearer; uses `state`) |
| GET | `/*` | serves `../app/dist` (SPA fallback to index.html) |

For LinkedIn on Codex, each entry in `GET /api/agents` includes
`status.llm = {provider: "codex", model: string, usage: {runs_7d, tokens_7d, input_7d, cached_7d, output_7d, limits, yield: {"5h": number, weekly: number}}}`.
The seven-day counters are integers scoped to the agent. `tokens_7d` is input plus output, with cached input already included in input.
`limits` is account-wide and is either `null` or
`{plan_type: string|null, primary: {used_percent: number|null, resets_at: number|null, stale: boolean}, secondary: {used_percent: number|null, resets_at: number|null, stale: boolean}, stale: boolean}`.
Reset times are Unix seconds. The top-level `stale` mirrors the primary window.

A scheduled yield publishes `run` with `{agent, job, state: "yielded", reason}`.
A scheduled Codex usage-limit failure publishes `alert` with `{agent, job, message}` and sends one push per limit window.
