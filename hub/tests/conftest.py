from datetime import UTC, datetime

import pytest

from hub.config import Settings
from hub.core import codex_runner, db
from hub.core.db import Action, Approval
from hub.core.plugin import Plugin, RateLimit


class FakePlugin(Plugin):
    name = "fake"
    title = "Fake agent"

    def __init__(self):
        self.limits = {"comment": RateLimit(per_day=10, per_week=30)}
        self.jobs = []
        self.actions = []
        self.approvals = []

    def rate_limits(self):
        return self.limits

    def chat_agent(self):
        return None

    def scheduled_jobs(self):
        return self.jobs

    def dedupe_key(self, action: Action):
        target = action.payload.get("target")
        if target is not None:
            return f"{self.name}:{action.kind}:{target}"
        return None

    async def execute_action(self, action: Action):
        self.actions.append(action.id)
        return {"sent": action.id}

    async def execute_approval(self, approval: Approval):
        self.approvals.append(approval.id)
        return {"published": approval.id}


@pytest.fixture(autouse=True)
def block_real_codex(monkeypatch):
    async def blocked(*args, **kwargs):
        pytest.fail("Tests must inject a fake Codex subprocess.")

    monkeypatch.setattr(codex_runner, "_spawn", blocked)


@pytest.fixture(autouse=True)
def isolated_codex_home(tmp_path_factory, monkeypatch):
    """Never read the owner's real ~/.codex in tests."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path_factory.mktemp("codex_home")))
    monkeypatch.setitem(codex_runner._GLOBAL_CACHE, "at", 0.0)
    monkeypatch.setitem(codex_runner._GLOBAL_CACHE, "value", None)


@pytest.fixture(autouse=True)
def disable_dotenv(monkeypatch):
    from hub.config import get_settings

    monkeypatch.setitem(Settings.model_config, "env_file", None)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def memory_db(monkeypatch):
    monkeypatch.setattr(db, "_engine", None)
    engine = db.get_engine("sqlite://")
    yield engine
    engine.dispose()


@pytest.fixture
def settings(tmp_path, monkeypatch):
    settings = Settings(timezone="Europe/Warsaw", data_dir=tmp_path, _env_file=None)
    monkeypatch.setattr("hub.core.guard.get_settings", lambda: settings)
    # Never read the owner's real Canvas token (data/secrets or hub/.env) in tests.
    monkeypatch.setattr("hub.agents.athena.token_store.get_settings", lambda: settings)
    return settings


@pytest.fixture
def plugin():
    return FakePlugin()


@pytest.fixture
def now():
    return datetime(2026, 11, 29, 23, 20, tzinfo=UTC)  # Monday in Warsaw
