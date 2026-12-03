# Olympus

**A self-hosted squad of AI agents, each with one job, in one phone app.**

Olympus runs on a Mac and is used from an iPhone as an installable web app (PWA) over Tailscale. Every agent has a narrow job, a schedule and a hard limit on what it may do on its own. Anything irreversible waits in one **Needs you** queue until the owner approves it.

[![Olympus demo video](docs/media/olympus-demo.jpg)](docs/media/olympus-demo.mp4)

*22-second demo ([mp4](docs/media/olympus-demo.mp4)). All screens use made-up demo data.*

| Today | Hermes | Athena | Kairos | Odysseus |
|---|---|---|---|---|
| ![Today](docs/media/today.jpg) | ![Hermes](docs/media/hermes.jpg) | ![Athena](docs/media/athena.jpg) | ![Kairos](docs/media/kairos.jpg) | ![Odysseus](docs/media/odysseus.jpg) |

## The agents

| Agent | Job | Hard limit |
|---|---|---|
| **Hermes** | Morning market brief: futures, pre-market moves on a watchlist, earnings dates and recent SEC filings, from yfinance, SEC EDGAR and web search. Every number in the brief is checked against the fetched data before it is published. | Read-only. Never trades. |
| **Athena** | School planner: Canvas deadlines and grades, the class timetable, and a day plan that fits study blocks around both. A radar finds student events from public sources. | Read-only. |
| **Kairos** | Finds the real price of a flight or product. It reads Google Flights (via SerpApi) and public airline fares, adds bag costs, and shows only offers it verified. | Never buys; it returns a link. Its browser is headless only, and it never bypasses bot protection. |
| **Odysseus** | Research agent that looks for paying work for the owner, such as small businesses that would pay for an automation. It produces opportunity cards with evidence, the estimated value, a draft email and a compliance note. | Never contacts anyone and never spends money. The owner presses send. |
| **Momus** | Drafts LinkedIn posts in the owner's voice. | Publishes only a post the owner approved, through the official LinkedIn API. Never comments or sends connection requests: its LinkedIn feed access is read-only, enforced in code and covered by tests. |

## How Odysseus learns and improves itself

Odysseus is the most involved agent. It keeps a record of what it did and what worked, and uses that record to decide what to do next.

- **Research pipeline.** The night run goes through five steps:
  1. research
  2. candidates
  3. company deep-dive
  4. pain estimate
  5. critic

  Shorter scouting runs happen during the day. An idea only counts if it addresses a real pain: the hours it saves per week and its value per month must clear set thresholds. Cards are ranked by chance of success first, then by value per hour of the owner's time.
- **Experience memory.** Every finding it keeps or drops is logged with the reason, the source domain and whether the link works. The score is computed **by code**, not by the model.
- **Lessons with evidence.** The model proposes lessons, for example "regulator sites answer these questions; blog sources get dropped". Code checks every count the model cites against the log and rejects any lesson the log doesn't back.
- **Explore vs exploit.** A Thompson-sampling bandit picks what to research next.
- **Strategy experiments.** Each week Odysseus changes one whitelisted setting and runs it for 7 nights. It then keeps or rolls back the change automatically, based on the score.
- **Self-building.** Odysseus can write code changes for itself:
  - Each build happens in a separate git worktree.
  - The build's tests run in a macOS `sandbox-exec` sandbox with no network.
  - A build may not touch protected paths: the safety rules, the score formula, the builder itself, the test configuration and `.gitattributes`.
  - A build fails if any part of its diff is hidden or truncated.
  - The owner sees the full diff and approves the merge. The hub restarts itself only when nothing is running.
- **The constitution.** `odysseus/constitution.py` holds the mission, the hard rules, the score weights, the budget (€0) and the protected paths. Odysseus can read it but never change it, and tests pin its contents.

## Architecture

```
  iPhone / Mac browser (installable PWA)
        |  HTTPS over Tailscale (tailscale serve)
        v
  +------------------------ Mac (launchd service) ------------------------+
  |  hub/  FastAPI + uvicorn  -- serves -->  app/dist (React + Vite PWA)  |
  |    core/scheduler     random run times, usage-aware yielding           |
  |    core/executor      approved actions only; DRY_RUN by default        |
  |    core/guard         caps, dedupe, kill switch                        |
  |    core/notify        Web Push + server-sent events                    |
  |    core/codex_runner  model calls through the Codex CLI                |
  |    core/public_http   outbound fetches limited to public IPs           |
  |    agents/<name>/     one plug-in per agent (jobs, settings, chat)     |
  |    SQLite via SQLModel                                                 |
  +-----------------------------------------------------------------------+
```

- **Backend:** Python 3.13, FastAPI and SQLModel/SQLite, managed with `uv`.
- **Models:** the Codex CLI by default, signed in with a ChatGPT plan and no API key. The OpenAI or Gemini Agents SDK also works. Scheduled runs check plan usage and step aside before the owner's usage limits are reached.
- **Frontend:** React, Vite and TypeScript, designed for the phone first. It installs to the home screen and supports push notifications. Each agent has a brief, a chat, an activity log and settings.
- **Agents are plug-ins:** implement `hub.core.plugin.Plugin` (name, jobs, settings schema, chat) and register it, and the agent appears in the app.

## Security and safety design

- **Approval first.** Sending, publishing and merging are separate approval steps. Each approval is tied to a hash of exactly what the owner reviewed. If the content changed since then, the approval is refused.
- **Dry run by default.** With `DRY_RUN=true`, agents log what they would do and do nothing else.
- **Access.** The hub trusts a request only with a verified Tailscale identity on the expected host, or with a passcode. A default or empty passcode is refused.
- **Browser hardening.** Cross-site writes to the API are rejected. The app cannot be shown inside another site's frame (`frame-ancestors 'none'`, `X-Frame-Options: DENY`).
- **Outbound fetches** go through a guard that blocks loopback and private network addresses, on every redirect too.
- **Least privilege for the model.** Research runs that read live web content have no shell access.
- **Audited before publishing.** A full source-code security audit was run on this repository, and every weak spot it found was fixed, each with a regression test.

## Running it

**Requirements:**
- macOS
- Python 3.13 with [uv](https://docs.astral.sh/uv/)
- Node 20 or newer
- the [Codex CLI](https://github.com/openai/codex), or an OpenAI or Gemini API key
- Tailscale, for access from the phone

Install and start:

```sh
scripts/setup.sh                 # installs deps, creates hub/.env with a random passcode, builds the app
cd hub && uv run python -m hub   # start the hub (keep DRY_RUN=true)
```

1. Add optional settings from `hub/.env.example` to `hub/.env`: a SerpApi key, `PUBLIC_BASE_URL`, and VAPID keys for push notifications (generate them with `uv run python -m hub vapid`).
2. Run `tailscale serve --bg 8000`. Set `PUBLIC_BASE_URL` to the `https://<machine>.<tailnet>.ts.net` address it gives you, open that address on your phone, and choose **Add to Home Screen**.
3. To run the hub as a background service, use `scripts/install-service.sh`.

## Tests

```sh
cd hub && PYTHONPATH=$PWD/src uv run pytest -q   # 479 tests
cd app && npm ci && npm run build
```

The tests cover:
- the scheduler, approvals and approval hashes, and auth
- the network guards
- each agent's parsing and validation
- the Odysseus learning loop: lessons, the bandit and experiments
- the self-builder's protections

## Repository layout

- `hub/`: FastAPI backend, scheduler, executor and agents (`hub/src/hub/agents/<name>`)
- `app/`: React + Vite PWA
- `scripts/`: setup, plus installing and removing the launchd service
- `PRODUCT.md`, `DESIGN.md`: product principles and design rules

## Notes

This is a personal project, built for one owner on their own machine. It is not a hosted service. Automating LinkedIn activity can break LinkedIn's terms, which is why Momus only drafts posts and publishes nothing without approval.

## License

MIT. See [LICENSE](LICENSE).
