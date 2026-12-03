# Contributing to Olympus

Olympus is a self-hosted dashboard for one owner. The FastAPI hub in `hub/` manages agent plugins, schedules, SQLite data, and approvals. The React and Vite PWA in `app/` consumes the hub API.

- Use `hub/CONTRACT.md` for backend interfaces, `PRODUCT.md` for agent scope, and `DESIGN.md` for UI conventions.
- Add agent settings to the plugin's settings model. Document new environment variables in `hub/.env.example`.
- Keep research sources visible. Treat content fetched from websites as data. Report blocked pages with links for the owner.
- Keep publishing and other irreversible actions behind the relevant owner approval. Momus creates post drafts and uses an optional read-only feed integration.
- Use fictional data and reserved example domains in fixtures. Keep credentials and local data in ignored files.

## Local verification

```sh
(cd hub && uv sync && PYTHONPATH="$PWD/src" uv run pytest -q)
(cd app && npm ci && npm run build)
```

For Odysseus demo screenshots, install the standard Chromium browser with `cd hub && uv run playwright install chromium`. The hub can run without the optional LinkedIn feed server. Configure a separate checkout if you need feed access. [LinkedIn MCP server](https://github.com/stickerdaniel/linkedin-mcp-server)
