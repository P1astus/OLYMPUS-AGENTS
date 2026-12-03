import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anyio
import pytest
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from hub.agents.linkedin.mcp import READ_TOOLS, LinkedInMCP
from hub.config import get_settings


@pytest.fixture
def mcp(tmp_path):
    get_settings().linkedin_mcp_dir = tmp_path
    return LinkedInMCP()


async def test_unconfigured_mcp_stays_off():
    instance = LinkedInMCP()
    await instance.start()
    assert not instance.available
    await instance.stop()


async def test_only_allows_read_tools(mcp):
    result = text_result("Feed contents")
    client = attach_session(mcp, result=result)
    server = mcp.read_server()
    assert {tool.name for tool in await server.list_tools()} == set(READ_TOOLS)
    for name in ("comment_on_post", "connect_with_person", "send_message", "dismiss_job"):
        with pytest.raises(ValueError, match="not allowed"):
            await server.call_tool(name, {})
    client.call_tool.assert_not_called()
    assert await server.call_tool("get_feed", {}) == result
    assert client.call_tool.await_args.args[0] == "get_feed"


def text_result(text, **kwargs):
    return CallToolResult(content=[TextContent(type="text", text=text)], **kwargs)


def attach_session(mcp, *, result=None):
    names = [*READ_TOOLS, "comment_on_post", "connect_with_person", "send_message", "dismiss_job"]
    tools = [Tool(name=name, inputSchema={"type": "object"}) for name in names]
    session = SimpleNamespace(
        list_tools=AsyncMock(return_value=ListToolsResult(tools=tools)),
        call_tool=AsyncMock(return_value=result),
    )
    mcp.read_server().session = session
    return session


async def test_reads_share_one_browser_lock(mcp):
    client = attach_session(mcp)
    read_started = asyncio.Event()
    release_read = asyncio.Event()

    async def call(name, args):
        if name == "get_feed":
            read_started.set()
            await release_read.wait()
        return text_result('{"status":"connected"}')

    client.call_tool.side_effect = call
    read = asyncio.create_task(mcp.read_server().call_tool("get_feed", {}))
    await read_started.wait()
    second_read = asyncio.create_task(mcp.read_server().call_tool("search_posts", {}))
    await asyncio.sleep(0)
    assert client.call_tool.await_count == 1
    release_read.set()
    await asyncio.gather(read, second_read)
    assert [call.args[0] for call in client.call_tool.await_args_list] == [
        "get_feed", "search_posts"
    ]


async def test_stdio_lifecycle_is_owned_by_one_task(monkeypatch, mcp):
    server = mcp.read_server()
    scope = anyio.CancelScope()

    async def connect():
        scope.__enter__()
        attach_session(mcp)

    async def cleanup():
        scope.__exit__(None, None, None)
        server.session = None

    connect_mock = AsyncMock(side_effect=connect)
    monkeypatch.setattr(server, "connect", connect_mock)
    monkeypatch.setattr(server, "cleanup", cleanup)
    assert not mcp.available
    await asyncio.gather(mcp.start(), mcp.start())
    connect_mock.assert_awaited_once()
    assert mcp.available
    await asyncio.create_task(mcp.stop())
    assert not mcp.available
