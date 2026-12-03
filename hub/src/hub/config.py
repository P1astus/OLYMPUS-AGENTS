"""Hub settings, loaded from environment / hub/.env."""

import os
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BeforeValidator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _find_hub_root() -> Path:
    """The hub/ folder: HUB_ROOT env var, else the source checkout this file
    lives in, else the working directory (non-editable installs put this file
    inside .venv, so __file__ alone is not enough)."""
    if env := os.environ.get("HUB_ROOT"):
        return Path(env).expanduser().resolve()
    source = Path(__file__).resolve().parents[2]
    if (source / "pyproject.toml").exists() and (source / "src" / "hub").is_dir():
        return source
    for candidate in (Path.cwd(), *Path.cwd().parents):
        if (candidate / "pyproject.toml").exists() and (candidate / "src" / "hub").is_dir():
            return candidate
    raise RuntimeError("Cannot locate the hub folder; run from hub/ or set HUB_ROOT.")


HUB_ROOT = _find_hub_root()
REPO_ROOT = HUB_ROOT.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=HUB_ROOT / ".env", extra="ignore")

    llm_provider: Literal["codex", "openai", "gemini"] = "codex"
    codex_bin: str = "codex"
    codex_model: str = "gpt-6.2-sol"
    codex_effort: str = "medium"
    codex_light_effort: str = "low"
    # SEC EDGAR requires a contact email in the User-Agent.
    sec_contact_email: str = ""
    codex_yield_5h_percent: int = 80
    codex_yield_weekly_percent: int = 90
    codex_timeout_s: float = 900

    gemini_api_key: str = ""
    gemini_model: str = "gemini-flash-latest"  # alias tracks the newest Flash
    gemini_small_model: str = "gemini-flash-lite-latest"

    openai_api_key: str = ""
    serpapi_key: str = ""
    openai_model: str = "gpt-6.2"  # flagship; override in .env
    openai_small_model: str = "gpt-6.2-mini"

    app_passcode: str = "change-me"
    # Comma-separated Tailscale logins let in without the passcode when the
    # request arrives through `tailscale serve` (which adds a verified
    # Tailscale-User-Login header). Empty = passcode only.
    trusted_tailscale_logins: str = ""
    host: str = "127.0.0.1"  # tailscale serve proxies HTTPS to this
    port: int = 8000
    public_base_url: str = ""  # Tailscale host and OAuth redirect

    timezone: str = "Europe/Warsaw"
    active_start_hour: int = 8
    active_end_hour: int = 21

    dry_run: bool = True  # safe default: log writes, never execute them

    data_dir: Path = HUB_ROOT / "data"
    linkedin_mcp_dir: Annotated[Path | None, BeforeValidator(lambda value: value or None)] = None

    linkedin_client_id: str = ""
    linkedin_client_secret: str = ""

    canvas_base_url: str = ""
    canvas_token: str = ""

    vapid_public_key: str = ""
    vapid_private_key: str = ""
    vapid_subject: str = "mailto:owner@example.com"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "hub.db"


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    s.data_dir.mkdir(parents=True, exist_ok=True)
    return s
