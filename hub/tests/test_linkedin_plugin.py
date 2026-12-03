import json
import sys
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlmodel import select

from hub.agents import load_plugins
from hub.agents.linkedin import LinkedInPlugin, agents
from hub.agents.linkedin import plugin as linkedin
from hub.agents.linkedin.settings import save_settings
from hub.core.db import Approval, ApprovalStatus, session
from hub.core.plugin import Registry

API_MODULE = "hub.agents.linkedin.linkedin_api"


def test_registered_plugin_only_schedules_drafts():
    registry = Registry()
    load_plugins(registry)
    plugin = registry.get("linkedin")
    assert plugin.title == "LinkedIn"
    assert plugin.rate_limits() == {}
    assert [job.name for job in plugin.scheduled_jobs()] == ["draft_post"]


async def test_startup_failure_leaves_chat_available(monkeypatch, caplog):
    monkeypatch.setattr(linkedin, "get_settings", lambda: SimpleNamespace(llm_provider="openai"))
    monkeypatch.setitem(sys.modules, API_MODULE, None)
    mcp = SimpleNamespace(
        start=AsyncMock(side_effect=RuntimeError("stdio unavailable")), stop=AsyncMock(), available=False
    )
    plugin = LinkedInPlugin(mcp)
    await plugin.startup()
    assert "failed to start" in caplog.text
    assert await plugin.status() == {
        "mcp_available": False, "connected": False, "expires_at": None, "days_left": None
    }
    chat = plugin.chat_agent()
    assert not chat.mcp_servers
    assert {tool.name for tool in chat.tools} == {
        "get_status", "draft_post", "update_settings", "pause", "resume"
    }
    await plugin.shutdown()
    mcp.stop.assert_awaited_once()


async def test_revise_and_publish_post(monkeypatch):
    openai = SimpleNamespace(llm_provider="openai")
    monkeypatch.setattr(linkedin, "get_settings", lambda: openai)
    monkeypatch.setattr(agents, "get_settings", lambda: openai)
    publish = AsyncMock(return_value={"post_urn": "urn:li:share:123", "url": "https://example.org"})
    status = Mock(return_value={"connected": True, "expires_at": "2026-12-31", "days_left": 32})
    api = SimpleNamespace(publish=publish, status=status)
    monkeypatch.setitem(sys.modules, API_MODULE, SimpleNamespace(LinkedInAPI=lambda: api))
    revised = agents.PostDraft(title="New title", text="Revised post", hashtags=["#Latency", "Python"])
    run = AsyncMock(return_value=SimpleNamespace(final_output=revised))
    monkeypatch.setattr(agents.Runner, "run", run)
    plugin = LinkedInPlugin(SimpleNamespace(available=True))
    original = Approval(kind="post", title="Old title", payload={"text": "Old body", "hashtags": []})
    result = await plugin.revise_approval(original, "Make the core idea clearer.")
    assert result == revised.model_dump()
    writer, prompt = run.await_args.args
    assert writer.output_type is agents.PostDraft
    assert json.loads(prompt) == {
        "original": {"title": "Old title", "text": "Old body", "hashtags": []},
        "owner_instruction": "Make the core idea clearer.",
    }
    publish.assert_not_called()
    approval = Approval(kind="post", payload=result)
    with pytest.raises(ValueError, match="approved"):
        await plugin.execute_approval(approval)
    publish.assert_not_awaited()
    approval.status = ApprovalStatus.approved
    assert (await plugin.execute_approval(approval))["post_urn"] == "urn:li:share:123"
    publish.assert_awaited_once_with("Revised post\n\n#Latency #Python")
    assert await plugin.status() == {"mcp_available": True, **status.return_value}


async def test_scheduled_drafts_apply_local_week_cap_and_notify(monkeypatch):
    notifier = SimpleNamespace(publish=Mock(), push=AsyncMock())
    monkeypatch.setitem(sys.modules, "hub.core.notify", SimpleNamespace(notifier=notifier))
    openai = SimpleNamespace(llm_provider="openai", timezone="Europe/Amsterdam")
    monkeypatch.setattr(linkedin, "get_settings", lambda: openai)
    monkeypatch.setattr(agents, "get_settings", lambda: openai)
    # Sunday in UTC, Monday in the owner's timezone.
    now = datetime(2026, 11, 29, 23, 30, tzinfo=UTC)
    monkeypatch.setattr(linkedin, "utcnow", lambda: now)
    run = AsyncMock(return_value=SimpleNamespace(
        final_output=agents.PostDraft(title="New title", text="New post", hashtags=["Python"])
    ))
    monkeypatch.setattr(agents.Runner, "run", run)
    save_settings({"posts_per_week": 1})
    with session() as db:
        db.add(Approval(
            agent="linkedin", kind="post", created_at=datetime(2026, 11, 29, 22, 59, tzinfo=UTC)
        ))
        db.commit()
    plugin = LinkedInPlugin(SimpleNamespace())
    monkeypatch.setattr(plugin, "_token_reminder", AsyncMock())
    draft = plugin.scheduled_jobs()[0]
    await draft.run()
    with session() as db:
        approval = db.exec(select(Approval).where(Approval.title == "New title")).one()
        approval.created_at = now
        db.add(approval)
        db.commit()
    await draft.run()
    run.assert_awaited_once()
    assert notifier.push.await_args.args[0] == "New post draft to approve"
    notifier.publish.assert_called_once_with("approval", {"id": 2, "agent": "linkedin", "kind": "post"})
