from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from httpx import ASGITransport, AsyncClient

from hub.agents.linkedin import LinkedInPlugin, agents, codex, plugin
from hub.agents.linkedin.mcp import READ_TOOLS
from hub.agents.linkedin.settings import load_settings
from hub.api import create_app
from hub.config import Settings
from hub.core import codex_runner, executor, notify
from hub.core.db import (
    Approval, ApprovalStatus, ChatMessage, CodexChatThread, CodexRun,
    select, session, utcnow,
)
from hub.core.plugin import Registry


@pytest.fixture
def linkedin(monkeypatch, tmp_path):
    settings = Settings(_env_file=None, llm_provider="codex", data_dir=tmp_path, dry_run=True)
    for module in (codex, codex_runner, agents, plugin):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    bus = SimpleNamespace(publish=Mock(), push=AsyncMock())
    monkeypatch.setattr(notify, "notifier", bus)
    monkeypatch.setattr(codex, "notifier", bus)
    instance = LinkedInPlugin(SimpleNamespace(available=True))
    monkeypatch.setattr(instance, "_token_reminder", AsyncMock())
    return instance, bus


def _result(output, thread=None):
    return codex_runner.CodexResult(output, thread, {}, None, [])


async def test_scheduled_yield_skips_codex(linkedin, monkeypatch):
    instance, bus = linkedin
    run = AsyncMock()
    monkeypatch.setattr(codex_runner, "run_codex", run)
    with session() as db:
        db.add(CodexRun(agent="other", label="other:chat", ok=True, duration_s=1,
                        primary_used_percent=81, primary_resets_at=int((utcnow() + timedelta(hours=1)).timestamp())))
        db.commit()
    for job in instance.scheduled_jobs():
        await job.run()
    run.assert_not_awaited()
    assert [call.args[1]["state"] for call in bus.publish.call_args_list] == ["yielded"]
    status = (await instance.status())["llm"]
    assert status["provider"] == "codex" and status["model"] == "gpt-6.2-sol"
    assert status["usage"]["runs_7d"] == 0 and status["usage"]["limits"]["primary"]["used_percent"] == 81


async def test_subscription_failure_pushes_once_without_pausing(linkedin, monkeypatch):
    instance, bus = linkedin
    run = AsyncMock(side_effect=codex_runner.CodexUsageLimitError("usage limit reached"))
    monkeypatch.setattr(codex_runner, "run_codex", run)
    await instance.scheduled_jobs()[0].run()
    await instance.scheduled_jobs()[0].run()
    assert not agents.is_paused()
    assert bus.push.await_count == 1
    assert [call.args[0] for call in bus.publish.call_args_list] == ["alert", "alert"]
    assert bus.publish.call_args.args[1]["message"] == "Codex usage limit reached — LinkedIn session skipped"


def _chat_action(action, topic_hint="", settings_json=""):
    return {"type": action, "topic_hint": topic_hint, "settings_json": settings_json}


async def test_chat_actions_require_owner_confirmation(linkedin, monkeypatch):
    instance, bus = linkedin
    initial_topics = load_settings().topics
    chat_turns = iter([
        [_chat_action("pause"), _chat_action("draft_post", "Latency tails"),
         _chat_action("update_settings", settings_json='{"topics":["latency"]}'),
         _chat_action("update_settings", settings_json='{"posts_per_week":-1}')],
        [_chat_action("resume"), _chat_action("update_settings", settings_json='{"unknown":true}')],
    ])

    async def fake(prompt, schema, **kwargs):
        if kwargs["label"] == "linkedin:draft_post":
            assert not kwargs.get("mcp_tools")
            assert kwargs["effort"] == "medium"
            assert "Latency tails" in prompt and "120–250 words" in prompt
            assert schema["additionalProperties"] is False
            return _result({"title": "Latency", "text": "Draft text", "hashtags": ["Latency"]})
        assert kwargs["effort"] == "low"
        assert kwargs["mcp_tools"] == list(READ_TOOLS)
        assert all(field in prompt for field in ("paused", "pending_approvals", "upcoming"))
        kwargs["on_event"]({"type": "item.started", "item": {"type": "mcp_tool_call", "tool": "get_feed"}})
        return _result({"reply": "Here you go.", "actions": next(chat_turns)}, "chat-thread")

    run = AsyncMock(side_effect=fake)
    monkeypatch.setattr(codex_runner, "run_codex", run)
    monkeypatch.setattr(codex_runner, "should_yield", lambda: (True, "weekly"))
    events = [event async for event in instance.chat("Pause, draft a post and update my topics.")]
    assert events[:2] == [
        ("status", {"text": "Working…"}), ("status", {"text": "Reading your feed…"}),
    ]
    event, reply = events[-1]
    assert event == "done"
    assert "Review the proposed actions in Approvals" in reply["text"]
    assert "The proposed settings update was invalid." in reply["text"]
    assert not agents.is_paused()
    assert load_settings().topics == initial_topics and load_settings().posts_per_week == 2
    assert run.await_count == 1
    assert [call.args[1]["kind"] for call in bus.publish.call_args_list] == ["chat_action"] * 3
    with session() as db:
        assert db.get(CodexChatThread, "linkedin").thread_id == "chat-thread"
        proposals = db.exec(select(Approval).order_by(Approval.id)).all()
        assert [p.payload["type"] for p in proposals] == ["pause", "draft_post", "update_settings"]
        assert all(p.status == ApprovalStatus.pending for p in proposals)
        messages = db.exec(select(ChatMessage).order_by(ChatMessage.id)).all()
        assert [row.role for row in messages] == ["user", "assistant"]
        assert messages[1].text == reply["text"]

    registry = Registry()
    registry.register(instance)
    settings = codex.get_settings().model_copy(update={"app_passcode": "test-auth", "dry_run": False})
    app = create_app(start_background=False, registry=registry, settings=settings)
    app.state.executor = executor.Executor(app.state.guard, bus, dry_run=False)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers={"Authorization": "Bearer test-auth"},
    ) as client:
        async def confirm(action_type):
            pending = (await client.get("/api/approvals")).json()
            proposal = next(p for p in pending if p["kind"] == "chat_action" and p["payload"]["type"] == action_type)
            url = f"/api/approvals/{proposal['id']}"
            assert (await client.post(url, json={"decision": "approve"})).status_code == 409
            response = await client.post(url, json={"decision": "approve", "payload_hash": proposal["payload_hash"]})
            assert response.status_code == 200 and response.json()["status"] == "executed"
            return response.json()["result"]

        assert await confirm("pause") == {"paused": True}
        assert agents.is_paused()
        assert await confirm("update_settings") == {"settings_updated": True}
        assert load_settings().topics == ["latency"]
        draft = await confirm("draft_post")
        with session() as db:
            post = db.get(Approval, draft["draft_approval_id"])
            assert (post.kind, post.status, post.payload["title"]) == ("post", ApprovalStatus.pending, "Latency")
        more = [event async for event in instance.chat("Resume.")]
        assert "Review the proposed actions in Approvals" in more[-1][1]["text"]
        assert run.await_args.kwargs["resume_thread"] == "chat-thread"
        assert agents.is_paused()
        assert await confirm("resume") == {"paused": False}
        assert not agents.is_paused()


async def test_chat_falls_back_to_recent_history_if_thread_is_missing(linkedin, monkeypatch):
    instance, _ = linkedin
    with session() as db:
        db.add(CodexChatThread(agent="linkedin", thread_id="missing"))
        db.add(ChatMessage(agent="linkedin", role="assistant", text="Your previous answer."))
        db.commit()
    run = AsyncMock(side_effect=[
        codex_runner.CodexError("No session found with ID missing"),
        _result({"reply": "New answer.", "actions": []}, "replacement"),
    ])
    monkeypatch.setattr(codex_runner, "run_codex", run)
    instance.mcp.available = False
    result = [event async for event in instance.chat("Continue.")]
    assert run.await_args.kwargs["mcp_tools"] == []
    assert result[-1] == ("done", {"text": "New answer."})
    assert run.await_args_list[0].kwargs["resume_thread"] == "missing"
    assert "resume_thread" not in run.await_args.kwargs
    assert "Your previous answer." in run.await_args.args[0]
    with session() as db:
        assert db.get(CodexChatThread, "linkedin").thread_id == "replacement"


async def test_revise_draft_uses_codex_without_mcp(linkedin, monkeypatch):
    instance, _ = linkedin
    run = AsyncMock(return_value=_result({"title": "New", "text": "New body", "hashtags": []}))
    monkeypatch.setattr(codex_runner, "run_codex", run)
    original = Approval(kind="post", title="Old", payload={"text": "Original body"})
    assert (await instance.revise_approval(original, "Make it clearer."))["title"] == "New"
    assert "Original body" in run.call_args.args[0] and "Make it clearer." in run.call_args.args[0]
    assert not run.call_args.kwargs.get("mcp_tools")
    assert run.call_args.kwargs["label"] == "linkedin:revise_post"
