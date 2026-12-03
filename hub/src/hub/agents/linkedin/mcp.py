"""Read-only connection to the optional LinkedIn MCP server."""

import asyncio
from pathlib import Path
from typing import Any

from agents.mcp import MCPServerStdio, create_static_tool_filter
from mcp.types import CallToolResult

from hub.config import get_settings

READ_TOOLS = (
    "get_feed",
    "search_posts",
    "get_person_profile",
    "get_my_profile",
    "search_people",
    "get_sidebar_profiles",
    "get_company_profile",
    "get_company_posts",
)


class _ReadServer(MCPServerStdio):
    def __init__(self, lock: asyncio.Lock, directory: Path) -> None:
        self._call_lock = lock
        super().__init__(
            params={
                "command": "uv",
                "args": [
                    "run", "--directory", str(directory),
                    "mcp-server-linkedin",
                ],
                # Import the server from its checkout even if macOS hides the
                # venv's editable .pth file (Python 3.13 skips hidden .pth).
                "env": {"PYTHONPATH": str(directory)},
            },
            name="LinkedIn",
            cache_tools_list=True,
            client_session_timeout_seconds=180,
            use_structured_content=True,
            tool_filter=create_static_tool_filter(allowed_tool_names=list(READ_TOOLS)),
        )

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        meta: dict[str, Any] | None = None,
    ) -> CallToolResult:
        if tool_name not in READ_TOOLS:
            raise ValueError(f"LinkedIn read tool is not allowed: {tool_name}")
        async with self._call_lock:
            return await super().call_tool(tool_name, arguments, meta=meta)


class LinkedInMCP:
    def __init__(self) -> None:
        self._call_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        directory = get_settings().linkedin_mcp_dir
        self._server = _ReadServer(self._call_lock, directory.expanduser().resolve()) if directory else None
        self._task: asyncio.Task[None] | None = None
        self._closing = asyncio.Event()

    @property
    def available(self) -> bool:
        return self._server is not None and self._server.session is not None

    def read_server(self) -> MCPServerStdio:
        if self._server is None:
            raise RuntimeError("LinkedIn MCP is not configured.")
        return self._server

    async def _serve(self, ready: asyncio.Future[None]) -> None:
        # The SDK transport opens AnyIO cancel scopes that must close in their
        # original task, even when the caller starts and stops us in different tasks.
        server = self.read_server()
        try:
            await server.connect()
        except BaseException as exc:
            if not ready.done():
                ready.set_exception(exc)
            raise
        try:
            ready.set_result(None)
            await self._closing.wait()
        finally:
            async with self._call_lock:
                await server.cleanup()

    async def start(self) -> None:
        async with self._lifecycle_lock:
            await self._start()

    async def _start(self) -> None:
        if self._server is None or self.available:
            return
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)
        ready = asyncio.get_running_loop().create_future()
        self._closing.clear()
        task = asyncio.create_task(self._serve(ready), name="linkedin-mcp")
        self._task = task
        try:
            await asyncio.shield(ready)
        except BaseException:
            if not ready.done():
                ready.cancel()
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._task = None
            raise

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            if self._task is not None:
                self._closing.set()
                try:
                    await self._task
                finally:
                    self._task = None
