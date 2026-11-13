"""The tool broker: one way in, for every MCP tool call in the system.

Responsibilities, in the order they happen on every call:

1. ``authorize(role, tool)`` - the per-agent allow-list. Routing to a server
   is derived from the authorisation result, so an unauthorised call cannot be
   routed at all.
2. Dispatch over MCP to the owning server, with a timeout.
3. Audit the invocation (tool, role, latency, outcome) - never the arguments,
   which can contain document text.

The broker holds one long-lived stdio session per server, opened on startup
and reused. Spawning a subprocess per tool call would dominate the latency of
a review and makes concurrency unpredictable.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import AsyncExitStack
from typing import Any

from mcp import Client, StdioServerParameters
from mcp.shared.exceptions import MCPError

from agentmesh.config import Settings, get_settings
from agentmesh.errors import ToolInvocationError, ToolPermissionDenied
from agentmesh.guardrails.audit import AuditAction, audit
from agentmesh.guardrails.permissions import AgentRole, ToolServer, authorize
from agentmesh.observability import get_logger, timed

log = get_logger(__name__)

SERVER_MODULES: dict[ToolServer, str] = {
    ToolServer.DOCUMENTS: "agentmesh.mcp_servers.documents",
    ToolServer.GRAPH: "agentmesh.mcp_servers.graph",
    ToolServer.TICKETING: "agentmesh.mcp_servers.ticketing",
}


class ToolBroker:
    """Routes authorised tool calls to the MCP server that owns them."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._clients: dict[ToolServer, Client] = {}
        self._lock = asyncio.Lock()
        self._started = False
        self._owner: asyncio.Task | None = None
        self._ready: asyncio.Future | None = None
        self._stop: asyncio.Event | None = None

    # -- lifecycle ----------------------------------------------------------

    async def start(self, servers: list[ToolServer] | None = None) -> None:
        """Open stdio sessions. Idempotent.

        The sessions are opened and closed inside one dedicated task. The MCP
        stdio client is built on anyio task groups, and a cancel scope has to
        be exited by the same task that entered it - startup and shutdown do
        not always run in the same task (a FastAPI lifespan, or a pytest
        session fixture, may use two), so owning the scope here rather than in
        the caller's task is what keeps shutdown clean.
        """
        async with self._lock:
            if self._started:
                return
            loop = asyncio.get_running_loop()
            self._ready = loop.create_future()
            self._stop = asyncio.Event()
            self._owner = asyncio.create_task(
                self._serve(servers or list(SERVER_MODULES)),
                name="mcp-broker-sessions",
            )
            await self._ready  # propagates any startup failure
            self._started = True

    async def _serve(self, servers: list[ToolServer]) -> None:
        assert self._ready is not None and self._stop is not None
        try:
            async with AsyncExitStack() as stack:
                for server in servers:
                    client = await stack.enter_async_context(Client(self._params(server)))
                    self._clients[server] = client
                    tools = await client.list_tools()
                    log.info(
                        "mcp.session.open",
                        server=server.value,
                        tools=[t.name for t in tools.tools],
                    )
                if not self._ready.done():
                    self._ready.set_result(None)
                await self._stop.wait()
        except Exception as exc:  # noqa: BLE001 - reported to the caller of start()
            self._clients.clear()
            if not self._ready.done():
                self._ready.set_exception(exc)
            else:
                log.error("mcp.sessions.crashed", error=type(exc).__name__)
        finally:
            self._clients.clear()
            log.info("mcp.sessions.closed")

    async def aclose(self) -> None:
        async with self._lock:
            if self._stop is not None:
                self._stop.set()
            if self._owner is not None:
                try:
                    await self._owner
                except Exception as exc:  # noqa: BLE001 - already logged in _serve
                    log.warning("mcp.sessions.close_error", error=type(exc).__name__)
            self._owner = None
            self._ready = None
            self._stop = None
            self._clients.clear()
            self._started = False

    async def __aenter__(self) -> ToolBroker:
        await self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    def _params(self, server: ToolServer) -> StdioServerParameters:
        import os
        import sys
        from pathlib import Path

        src = str(Path(__file__).resolve().parents[2])
        existing = os.environ.get("PYTHONPATH", "")
        env = {
            "PYTHONPATH": f"{src}{os.pathsep}{existing}" if existing else src,
            "PYTHONIOENCODING": "utf-8",
            # Child servers inherit configuration so they read the same data
            # directory and the same database as the parent process.
            "AGENTMESH_DATA_DIR": str(self.settings.data_dir),
            "AGENTMESH_STATE_DIR": str(self.settings.state_dir),
            "AGENTMESH_LOG_LEVEL": self.settings.log_level,
            "AGENTMESH_LOG_FORMAT": self.settings.log_format,
            "AGENTMESH_APPROVAL_SIGNING_KEY": (
                self.settings.approval_signing_key.get_secret_value()
            ),
        }
        return StdioServerParameters(
            command=self.settings.mcp_python_executable or sys.executable,
            args=["-m", SERVER_MODULES[server]],
            env=env,
        )

    # -- invocation ----------------------------------------------------------

    @property
    def is_running(self) -> bool:
        return self._started

    def available_tools(self, role: AgentRole) -> list[str]:
        from agentmesh.guardrails.permissions import tools_for

        return sorted(tools_for(role))

    async def call(
        self,
        role: AgentRole,
        tool: str,
        arguments: dict[str, Any] | None = None,
        *,
        review_id: str | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Authorise, dispatch and audit one tool call.

        Returns the tool's structured payload as a dict. Raises
        :class:`ToolPermissionDenied` if the role may not call the tool, and
        :class:`ToolInvocationError` if the server failed or the session is not
        open.
        """
        server = authorize(role, tool, review_id=review_id)  # raises on denial

        if not self._started or server not in self._clients:
            raise ToolInvocationError(
                f"No open MCP session for {server.value}",
                detail={"tool": tool, "server": server.value},
            )

        client = self._clients[server]
        wait = timeout or self.settings.mcp_tool_timeout_seconds
        arg_keys = sorted((arguments or {}).keys())

        try:
            with timed(
                log,
                "tool.invoked",
                tool=tool,
                server=server.value,
                role=role.value,
                review_id=review_id,
            ):
                # The timeout is handed to the MCP session rather than wrapped in
                # asyncio.wait_for. Cancelling an in-flight call from the outside
                # tears down the session's anyio cancel scope, which breaks every
                # later call on that server; the SDK's own read timeout unwinds
                # the request cleanly and leaves the session usable.
                result = await client.call_tool(
                    tool, arguments or {}, read_timeout_seconds=wait
                )
        except (TimeoutError, MCPError) as exc:
            audit(
                AuditAction.TOOL_INVOKED,
                review_id=review_id,
                actor=role.value,
                outcome="timeout",
                detail={"tool": tool, "server": server.value, "timeout_seconds": wait},
            )
            raise ToolInvocationError(
                f"Tool {tool!r} timed out after {wait}s",
                detail={"tool": tool, "server": server.value},
            ) from exc
        except ToolPermissionDenied:
            raise
        except Exception as exc:  # noqa: BLE001 - transport or server crash
            audit(
                AuditAction.TOOL_INVOKED,
                review_id=review_id,
                actor=role.value,
                outcome="error",
                detail={"tool": tool, "server": server.value, "error": type(exc).__name__},
            )
            raise ToolInvocationError(
                f"Tool {tool!r} failed: {type(exc).__name__}",
                detail={"tool": tool, "server": server.value},
            ) from exc

        payload = _payload(result)
        failed = bool(result.is_error) or payload.get("ok") is False

        audit(
            AuditAction.TOOL_INVOKED,
            review_id=review_id,
            actor=role.value,
            outcome="rejected" if failed else "ok",
            detail={
                "tool": tool,
                "server": server.value,
                "argument_keys": arg_keys,
                "error": payload.get("error") if failed else None,
            },
        )

        if result.is_error:
            raise ToolInvocationError(
                f"Tool {tool!r} reported an error",
                detail={"tool": tool, "server": server.value, "payload": payload},
            )
        return payload


def _payload(result) -> dict[str, Any]:
    """Pull the structured payload out of an MCP CallToolResult."""
    if result.structured_content:
        content = result.structured_content
        # Tools annotated with a non-object return type get wrapped in {"result": ...}.
        if set(content.keys()) == {"result"} and isinstance(content["result"], dict):
            return content["result"]
        return content

    for block in result.content or []:
        text = getattr(block, "text", None)
        if not text:
            continue
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed

    texts = [getattr(b, "text", "") for b in (result.content or [])]
    return {"ok": not result.is_error, "text": "\n".join(t for t in texts if t)}


_broker: ToolBroker | None = None


def get_broker() -> ToolBroker:
    global _broker
    if _broker is None:
        _broker = ToolBroker()
    return _broker


def set_broker(broker: ToolBroker | None) -> None:
    global _broker
    _broker = broker
