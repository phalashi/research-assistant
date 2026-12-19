from __future__ import annotations

import json
import os
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, Protocol

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER_SCRIPT = Path(__file__).resolve().parents[1] / "mcp_servers" / "web_tools_server.py"


class WebToolClient(Protocol):
    """Protocol for web search and webpage fetch tools (backed by MCP stdio)."""

    async def web_search(
        self,
        query: str,
        *,
        include_domains: list[str] | None = None,
        max_results: int = 5,
    ) -> dict[str, Any]: ...

    async def fetch_webpage(self, url: str) -> dict[str, Any]: ...


def _parse_tool_result(result: Any) -> dict[str, Any]:
    """Extract JSON dict from an official MCP CallToolResult."""
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        return structured

    content = getattr(result, "content", None) or []
    for block in content:
        text = getattr(block, "text", None)
        if isinstance(text, str) and text.strip():
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                return {"text": text}
    return {}


class MCPWebClient:
    """Manages the official MCP stdio subprocess lifecycle and tool calls."""

    def __init__(self, *, tavily_api_key: str | None = None) -> None:
        self._tavily_api_key = tavily_api_key
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None

    @property
    def is_connected(self) -> bool:
        return self._session is not None

    async def start(self) -> None:
        if self._session is not None:
            return
        env = dict(os.environ)
        if self._tavily_api_key:
            env["TAVILY_API_KEY"] = self._tavily_api_key

        params = StdioServerParameters(
            command=sys.executable,
            args=[str(SERVER_SCRIPT)],
            env=env,
        )
        stack = AsyncExitStack()
        read_stream, write_stream = await stack.enter_async_context(stdio_client(params))
        session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
        await session.initialize()
        self._stack = stack
        self._session = session

    async def close(self) -> None:
        if self._stack is not None:
            await self._stack.aclose()
        self._stack = None
        self._session = None

    async def list_tool_names(self) -> list[str]:
        if self._session is None:
            raise RuntimeError("MCPWebClient is not started.")
        response = await self._session.list_tools()
        return [tool.name for tool in response.tools]

    async def web_search(
        self,
        query: str,
        *,
        include_domains: list[str] | None = None,
        max_results: int = 5,
    ) -> dict[str, Any]:
        if self._session is None:
            raise RuntimeError("MCPWebClient is not started.")
        args: dict[str, Any] = {"query": query, "max_results": max_results}
        if include_domains is not None:
            args["include_domains"] = include_domains
        result = await self._session.call_tool("web_search", args)
        return _parse_tool_result(result)

    async def fetch_webpage(self, url: str) -> dict[str, Any]:
        if self._session is None:
            raise RuntimeError("MCPWebClient is not started.")
        result = await self._session.call_tool("fetch_webpage", {"url": url})
        return _parse_tool_result(result)
