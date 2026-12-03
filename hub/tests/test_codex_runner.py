import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hub.config import Settings
from hub.core import codex_runner as codex
from hub.core.db import CodexRun, select, session

SCHEMA = {
    "type": "object",
    "properties": {"reply": {"type": "string"}},
    "required": ["reply"],
    "additionalProperties": False,
}


class Process:
    def __init__(self, events=(), stderr=b"", returncode=0, hang=False):
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stderr.feed_data(stderr)
        self.stderr.feed_eof()
        for event in events:
            raw = event if isinstance(event, bytes) else json.dumps(event).encode()
            self.stdout.feed_data(raw + b"\n")
        if not hang:
            self.stdout.feed_eof()
        self.returncode = None if hang else returncode
        self.killed = False

    async def wait(self):
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9
        self.stdout.feed_eof()


@pytest.fixture
def cli(tmp_path, monkeypatch):
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", linkedin_mcp_dir=tmp_path / "mcp")
    monkeypatch.setattr(codex, "get_settings", lambda: settings)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    return settings


async def test_stream_persist_and_read_last_rollout(cli, monkeypatch):
    thread = "thread-123"
    item = {"id": "tool-1", "type": "mcp_tool_call", "tool": "get_feed"}
    usage = {"input_tokens": 28, "cached_input_tokens": 20, "output_tokens": 4,
             "reasoning_output_tokens": 2}
    events = [
        {"type": "thread.started", "thread_id": thread},
        {"type": "item.started", "item": item},
        {"type": "item.completed", "item": item},
        {"type": "future.event"},
        {"type": "turn.completed", "usage": usage},
    ]
    limits = {
        "limit_id": "codex", "plan_type": "plus",
        "primary": {"used_percent": 80.0, "resets_at": 2000000000},
        "secondary": {"used_percent": 65.0, "resets_at": 2000500000},
    }
    rollout = codex._sessions_root() / "2026/11/29" / f"rollout-test-{thread}.jsonl"
    output_file = {}

    async def spawn(*args, **kwargs):
        assert args[:3] == ("codex", "exec", "--json")
        assert "-s" in args and args[args.index("-s") + 1] == "read-only"
        assert "--ephemeral" not in args
        assert 'mcp_servers.linkedin.enabled_tools=["get_feed"]' in args
        assert 'model_reasoning_effort="low"' in args
        assert args[-4:] == ("resume", "--", thread, "[agent-hub:linkedin:chat]\nHello")
        assert json.loads(Path(args[args.index("--output-schema") + 1]).read_text()) == SCHEMA
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["cwd"] == cli.data_dir / "codex_work"
        assert "OPENAI_API_KEY" not in kwargs["env"] and "CODEX_API_KEY" not in kwargs["env"]
        path = Path(args[args.index("-o") + 1])
        path.write_text('{"reply": "Hi"}')
        output_file["path"] = path

        def flush():
            rollout.parent.mkdir(parents=True)
            rollout.write_text("\n".join([
                json.dumps({"payload": {"rate_limits": {"limit_id": "codex"}}}),
                '{"partial":',
                json.dumps({"payload": {"nested": [{"rate_limits": limits}]}}),
                json.dumps({"payload": {"rate_limits": {"limit_id": "separate"}}}),
            ]))

        asyncio.get_running_loop().call_later(0.02, flush)
        return Process([b"noise", *events])

    monkeypatch.setenv("OPENAI_API_KEY", "mock")
    monkeypatch.setenv("CODEX_API_KEY", "mock")
    monkeypatch.setattr(codex, "_spawn", spawn)
    seen = []
    result = await codex.run_codex(
        "Hello", SCHEMA, label="linkedin:chat", effort="low",
        mcp_tools=["get_feed"], resume_thread=thread, on_event=seen.append,
    )
    assert result == codex.CodexResult({"reply": "Hi"}, thread, usage, limits, ["get_feed"])
    assert seen == events
    assert not output_file["path"].exists()
    with session() as db:
        row = db.exec(select(CodexRun)).one()
        assert (row.agent, row.label, row.thread_id, row.ok) == ("linkedin", "linkedin:chat", thread, True)
        assert (row.input_tokens, row.cached_input_tokens, row.output_tokens) == (28, 20, 4)
        assert (row.primary_used_percent, row.secondary_used_percent, row.plan_type) == (80, 65, "plus")
        assert row.duration_s >= 0


@pytest.mark.parametrize(
    ("process", "output", "error", "match"),
    [
        ({"returncode": 3, "stderr": b"broken CLI"}, None, codex.CodexError, "status 3: broken CLI"),
        ({}, None, codex.CodexError, "Missing or invalid Codex output"),
        ({}, '{"reply":7}', codex.CodexError, "not of type"),
        ({}, '"You’ve hit your usage limit."', codex.CodexUsageLimitError, "usage limit"),
        ({"returncode": 1, "stderr": b"usage_limit_reached"}, None,
         codex.CodexUsageLimitError, "usage_limit_reached"),
        ({"events": [{"type": "turn.failed", "error": {"code": "usage_limit_reached"}}]}, None,
         codex.CodexUsageLimitError, "usage_limit_reached"),
        ({"events": [{"type": "turn.failed", "error": {"message": "server error"}}]}, '{"reply":"x"}',
         codex.CodexError, "server error"),
        ({"hang": True}, None, codex.CodexError, "timed out"),
    ],
)
async def test_failures_and_timeout(cli, monkeypatch, process, output, error, match):
    fake = Process(**process)

    async def spawn(*args, **kwargs):
        assert not any("mcp_servers." in arg for arg in args)
        if output is not None:
            Path(args[args.index("-o") + 1]).write_text(output)
        return fake

    monkeypatch.setattr(codex, "_spawn", spawn)
    with pytest.raises(error, match=match):
        await codex.run_codex("Hello", SCHEMA, label="linkedin:draft_post", timeout_s=0.01)
    assert fake.killed == process.get("hang", False)
    with session() as db:
        row = db.exec(select(CodexRun)).one()
        assert not row.ok and row.error


async def test_cancellation_kills_subprocess(cli, monkeypatch):
    fake = Process(hang=True)
    spawned = asyncio.Event()

    async def spawn(*args, **kwargs):
        spawned.set()
        return fake

    monkeypatch.setattr(codex, "_spawn", spawn)
    task = asyncio.create_task(codex.run_codex("Hello", SCHEMA, label="linkedin:chat"))
    await spawned.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert fake.killed


def test_usage_summary_and_window_staleness(cli, monkeypatch):
    now = datetime(2026, 11, 29, 12, tzinfo=UTC)
    monkeypatch.setattr(codex, "utcnow", lambda: now)
    assert codex.should_yield() == (False, "")
    with session() as db:
        db.add_all([
            CodexRun(agent="linkedin", label="linkedin:chat", ok=True, duration_s=1,
                     created_at=now - timedelta(days=8), input_tokens=2000),
            CodexRun(agent="other", label="other:chat", ok=True, duration_s=1,
                     created_at=now, input_tokens=40),
            CodexRun(agent="linkedin", label="linkedin:draft_post", ok=True, duration_s=1,
                     created_at=now, input_tokens=100, cached_input_tokens=80, output_tokens=10,
                     primary_used_percent=80, secondary_used_percent=90, plan_type="plus",
                     primary_resets_at=int((now + timedelta(hours=1)).timestamp()),
                     secondary_resets_at=int((now + timedelta(days=1)).timestamp())),
            CodexRun(agent="linkedin", label="linkedin:chat", ok=False, duration_s=1,
                     created_at=now, input_tokens=5),
        ])
        db.commit()
    assert "5h" in codex.should_yield()[1]
    assert codex.usage_summary("linkedin") == {
        "runs_7d": 2, "tokens_7d": 115, "input_7d": 105, "cached_7d": 80, "output_7d": 10,
        "limits": codex.latest_limits(), "yield": {"5h": 80, "weekly": 90},
    }
    assert codex.usage_summary()["runs_7d"] == 3
    now += timedelta(hours=1)
    assert codex.latest_limits()["stale"] is True
    assert "weekly" in codex.should_yield()[1]
    now += timedelta(days=1)
    assert codex.should_yield() == (False, "")


def _write_rollout(root, day, name, primary, secondary, mtime):
    import json as _json
    import os as _os

    folder = root / day
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"rollout-{name}.jsonl"
    limits = {"limit_id": "codex", "plan_type": "plus",
              "primary": {"used_percent": primary, "window_minutes": 300, "resets_at": 4102444800},
              "secondary": {"used_percent": secondary, "window_minutes": 10080, "resets_at": 4102444800}}
    path.write_text(_json.dumps({"payload": {"rate_limits": limits}}) + "\n")
    _os.utime(path, (mtime, mtime))
    return path


def test_latest_limits_sees_owners_own_newer_codex_use(monkeypatch):
    import time as _time

    from hub.core import codex_runner as runner

    root = runner._sessions_root()
    now = _time.time()
    _write_rollout(root, "2026/11/28", "old", 10.0, 50.0, now - 7200)
    _write_rollout(root, "2026/11/29", "owner", 85.0, 70.0, now - 60)
    limits = runner.latest_limits()
    assert limits["primary"]["used_percent"] == 85.0
    assert limits["secondary"]["used_percent"] == 70.0
    assert limits["plan_type"] == "plus"
    yielded, reason = runner.should_yield()
    assert yielded and "5h" in reason


def test_latest_limits_prefers_newer_hub_run_over_older_rollout(monkeypatch):
    import time as _time

    from hub.core import codex_runner as runner
    from hub.core.db import CodexRun, session

    _write_rollout(runner._sessions_root(), "2026/11/29", "stale", 95.0, 95.0, _time.time() - 3 * 86400)
    with session() as db:
        db.add(CodexRun(agent="linkedin", label="linkedin:draft_post", thread_id="t",
                        primary_used_percent=12.0, secondary_used_percent=40.0,
                        primary_resets_at=4102444800, secondary_resets_at=4102444800, ok=True, duration_s=1.0))
        db.commit()
    limits = runner.latest_limits()
    assert limits["primary"]["used_percent"] == 12.0
    assert runner.should_yield() == (False, "")


async def test_search_is_opt_in_and_keeps_read_only_flags(cli, monkeypatch):
    commands = []

    async def spawn(*args, **kwargs):
        commands.append(args)
        Path(args[args.index("-o") + 1]).write_text("{}")
        return Process()

    monkeypatch.setattr(codex, "_spawn", spawn)
    for search in (False, True):
        await codex.run_codex("Markets", {"type": "object"}, label="hermes:test", search=search)
    standard, searched = commands
    assert "--search" not in standard
    assert searched[1:3] == ("--search", "exec")
    assert searched[:1] + searched[2:searched.index("--output-schema")] == (
        standard[:standard.index("--output-schema")]
    )
    assert searched[searched.index("-s") + 1] == "read-only"


async def test_stale_high_reading_is_refreshed_once_before_blocking(monkeypatch):
    """After the owner resets their plan, an old 86% reading must not block every agent forever."""
    import time as _time
    from hub.core import codex_runner as cr

    readings = [(_time.time() - 3600, {"primary": {"used_percent": 86, "stale": False},
                                        "secondary": {"used_percent": 96, "stale": False}, "stale": False})]
    monkeypatch.setattr(cr, "_latest_reading", lambda: readings[-1])
    monkeypatch.setattr(cr, "latest_limits", lambda: readings[-1][1])
    monkeypatch.setitem(cr._PROBE_STATE, "at", 0.0)
    probes = []

    async def fake_run(*args, **kwargs):
        probes.append(kwargs["label"])
        readings.append((_time.time(), {"primary": {"used_percent": 0, "stale": False},
                                         "secondary": {"used_percent": 0, "stale": False}, "stale": False}))

    monkeypatch.setattr(cr, "run_codex", fake_run)
    assert (await cr.should_yield_fresh({"5h": 50, "weekly": 70}))[0] is False
    assert probes == ["hub:usage-probe"]
    # A fresh high reading blocks without another probe.
    readings.append((_time.time(), {"primary": {"used_percent": 90, "stale": False},
                                     "secondary": {"used_percent": 10, "stale": False}, "stale": False}))
    assert (await cr.should_yield_fresh({"5h": 50, "weekly": 70}))[0] is True
    assert probes == ["hub:usage-probe"]
