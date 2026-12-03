#!/usr/bin/env bash
# One-time setup: Python deps, hub/.env with a random passcode, and the PWA build.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HUB_DIR="$REPO_DIR/hub"
APP_DIR="$REPO_DIR/app"

need() {
    if ! command -v "$1" >/dev/null 2>&1; then
        echo "Missing required tool: $1 ($2)" >&2
        exit 1
    fi
}
need uv "install: brew install uv"
need node "install: brew install node"
need npm "comes with node"
need openssl "ships with macOS"

echo "==> Python dependencies (hub)"
(cd "$HUB_DIR" && uv sync)
# Python 3.13 ignores .pth files with the macOS "hidden" flag; make sure none are hidden.
chflags -R nohidden "$HUB_DIR/.venv" 2>/dev/null || true

echo "==> hub/.env"
if [ ! -f "$HUB_DIR/.env" ]; then
    cp "$HUB_DIR/.env.example" "$HUB_DIR/.env"
    passcode="$(openssl rand -hex 24)"
    # sed -i.bak works on both macOS (BSD) and GNU sed; the backup file is removed right away.
    sed -i.bak "s/^APP_PASSCODE=.*/APP_PASSCODE=${passcode}/" "$HUB_DIR/.env"
    rm -f "$HUB_DIR/.env.bak"
    chmod 600 "$HUB_DIR/.env"
    echo "Created hub/.env with a random APP_PASSCODE."
else
    echo "hub/.env already exists, leaving it unchanged."
fi

echo "==> PWA (app)"
if [ -f "$APP_DIR/package.json" ]; then
    (cd "$APP_DIR" && npm ci && npm run build)
else
    echo "app/package.json not found yet, skipping the frontend build."
fi

echo
echo "Setup done. Configure your LLM provider in hub/.env."
echo "Optional: configure Canvas, LinkedIn feed access, and LinkedIn posting in hub/.env."
echo "Start the hub with: cd hub && uv run python -m hub"
