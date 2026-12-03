# Olympus app (frontend)

Installable PWA (Vite + React + TypeScript) for the FastAPI hub in `../hub`. Phone-first. Add it to the home screen to get push notifications.

**Screens**
- **Today:** what needs the owner, plus the latest brief from each agent.
- **Agent screen:** per agent, with four tabs:
  - **Brief**, with dedicated views in `screens/briefs/` for Hermes, Athena, Kairos and Odysseus
  - **Chat**
  - **Activity**
  - **Settings**
- **Approvals ("Needs you"):** drafts, opportunity cards and code merges to review.
- **Settings:** global settings.
- **Login:** passcode sign-in, used only when the request has no trusted Tailscale identity.

Approving sends the `payload_hash` of the exact content shown. When the owner edits a draft, the app saves the edit first and then approves the new version.

## Dev

```sh
npm install
npm run dev          # http://localhost:5173, /api proxied to http://localhost:8000
```

Run the backend on :8000 first (`uv run python -m hub` in `../hub`). The service worker is disabled in dev.

## Build

```sh
npm run build                           # tsc -b && vite build -> dist/
npx tsc -p tsconfig.app.json --noEmit   # type-check only
node scripts/gen-icons.mjs              # regenerate public/ icons (optional)
```

## Serving

The hub serves `app/dist` at `/*`, falling back to `index.html` for unknown paths, while `/api/*` stays on the API. Build once; Node isn't needed at runtime. The app uses a hash router, so deep links work without server rewrites. The hub sends `index.html` and `sw.js` with no-cache headers, and the app reloads itself when a new build's service worker takes control.

Push notifications and the service worker need HTTPS (for example `tailscale serve`). On iPhone, the app must also be added to the Home Screen.
