"""The MCP client wrapper without its thread and its network."""

import asyncio
from contextvars import ContextVar
from types import SimpleNamespace

from common.constants import MCPServerType
from common.mcp_tool_call_conn import MCPToolCallSession


def bare_session(server_type: MCPServerType = MCPServerType.STREAMABLE_HTTP) -> MCPToolCallSession:
    """Build a wrapper without starting its background thread or network."""
    session = object.__new__(MCPToolCallSession)
    session._custom_header = {"X-Request-ID": "request-1"}
    session._credential_provider = None
    session._mcp_server = SimpleNamespace(
        id="compat-server",
        url=" http://127.0.0.1:8765/mcp ",
        server_type=server_type,
        headers={
            "Authorization": "Bearer ${token}",
            "X-Tenant": "${tenant}",
        },
    )
    session._server_variables = {"token": "fixture-token", "tenant": "tenant-1"}
    session._close = False
    session._initialized = asyncio.Event()
    session._shutdown_event = asyncio.Event()
    session._client_closed = asyncio.Event()
    session._init_error = None
    session._init_error_status = None
    session._http_auth_status = ContextVar(
        f"test_mcp_http_auth_status_{id(session)}",
        default=None,
    )
    session._client = None
    session._inflight_tasks = set()
    session._runner_future = None
    session._server_instructions = None
    session._server_capabilities = None
    session._protocol_version = None
    session._recent_logs = []
    session._last_tool_call_meta = None
    return session
