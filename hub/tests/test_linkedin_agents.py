import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agents.tool_context import ToolContext
from sqlmodel import select

from hub.agents.linkedin import agents
from hub.agents.linkedin.settings import LinkedInSettings, load_settings, save_settings
from hub.core.db import AgentSetting, Approval, session


async def invoke(tool, state=None, **params):
    arguments = json.dumps(params)
    context = ToolContext(
        context=state, tool_name=tool.name, tool_call_id="test-call", tool_arguments=arguments
    )
    return await tool.on_invoke_tool(context, arguments)


def test_settings_round_trip_preserves_pause():
    assert "Fill in" in load_settings().persona
    with session() as db:
        db.add(AgentSetting(agent="linkedin", paused=True))
        db.commit()
    data = LinkedInSettings(persona="I build compilers.", topics=["Compilers"], posts_per_week=3)
    assert save_settings(data.model_dump()) == load_settings() == data
    with session() as db:
        row = db.get(AgentSetting, "linkedin")
        assert row.paused and row.data["posts_per_week"] == 3
    assert all("description" in field for field in data.model_json_schema()["properties"].values())


async def test_chat_tools_save_settings_pause_and_create_approval(monkeypatch):
    monkeypatch.setattr(agents, "get_settings", lambda: SimpleNamespace(llm_provider="openai"))
    run = AsyncMock(return_value=SimpleNamespace(
        final_output=agents.PostDraft(title="Latency", text="A draft", hashtags=["Latency"])
    ))
    monkeypatch.setattr(agents.Runner, "run", run)
    assert await invoke(agents.pause) == "LinkedIn paused."
    assert (await invoke(agents.update_settings, topics=["Latency"], posts_per_week=0))["topics"] == [
        "Latency"
    ]
    assert load_settings().posts_per_week == 0
    assert agents.is_paused()
    assert await invoke(agents.draft_post, topic_hint="Latency tails") == 1
    assert run.await_args.args[0].output_type is agents.PostDraft
    with session() as db:
        row = db.exec(select(Approval)).one()
        assert row.kind == "post" and row.status == "pending"
        assert row.payload == {"title": "Latency", "text": "A draft", "hashtags": ["Latency"]}
    assert await invoke(agents.resume) == "LinkedIn resumed."
    assert not agents.is_paused()
