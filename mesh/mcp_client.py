"""Async MCP client used by the specialist agents.

One client instance == one MCP server connection (streamable HTTP). Every tool
call is wrapped in an audit record with its latency, whether the server reported
an error, and how much text came back, which is what makes the "which tool
earned its keep" question answerable after the fact.
"""
from __future__ import annotations

import asyncio
import json
import time
from contextlib import AsyncExitStack

from mcp import ClientSession

try:  # mcp >= 1.8
    from mcp.client.streamable_http import streamablehttp_client
except ImportError:  # pragma: no cover - older SDK layout
    from mcp.client.streamable_http import streamable_http_client as streamablehttp_client

from .audit import Audit

CALL_TIMEOUT_S = 30.0


def _content_text(result) -> str:
    chunks: list[str] = []
    for item in getattr(result, "content", []) or []:
        text = getattr(item, "text", None)
        if text:
            chunks.append(text)
    return "\n".join(chunks).strip()


class MCPClient:
    def __init__(self, name: str, url: str, audit: Audit | None = None):
        self.name = name
        self.url = url
        self.audit = audit
        self._stack: AsyncExitStack | None = None
        self.session: ClientSession | None = None

    async def __aenter__(self) -> "MCPClient":
        self._stack = AsyncExitStack()
        transport = await self._stack.enter_async_context(streamablehttp_client(self.url))
        read_stream, write_stream = transport[0], transport[1]
        self.session = await self._stack.enter_async_context(ClientSession(read_stream, write_stream))
        await self.session.initialize()
        return self

    async def __aexit__(self, *exc_info) -> None:
        if self._stack is not None:
            await self._stack.aclose()
        self._stack = None
        self.session = None

    async def list_tools(self) -> list[str]:
        assert self.session is not None, "MCPClient must be used as an async context manager"
        result = await self.session.list_tools()
        return [tool.name for tool in result.tools]

    async def call(self, tool: str, args: dict | None = None) -> dict:
        """Call a tool and return the parsed JSON payload the server dumped."""
        assert self.session is not None, "MCPClient must be used as an async context manager"
        args = args or {}
        started = time.perf_counter()
        ok = True
        error: str | None = None
        text = ""
        try:
            result = await asyncio.wait_for(self.session.call_tool(tool, args), timeout=CALL_TIMEOUT_S)
            text = _content_text(result)
            ok = not bool(getattr(result, "isError", False))
            if not ok:
                error = text[:300]
        except Exception as exc:
            ok = False
            error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            if self.audit is not None:
                self.audit.log(
                    "tool_call",
                    server=self.name,
                    tool=tool,
                    args=args,
                    ok=ok,
                    error=error,
                    result_chars=len(text),
                    latency_ms=round((time.perf_counter() - started) * 1000, 1),
                )
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"raw": text}
