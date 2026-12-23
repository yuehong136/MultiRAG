"""Authenticated Home HTTP probes. Only the two outbound transports and native falsey values are synthetic."""

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Event
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete
from sqlalchemy.orm import Session

from agent.tools.base import current_tool_call
from api.db.db_models import MCPServer
from api.db.services import tenant_llm_service
from common.constants import MCPServerType
from common.exceptions import UnknownToolOutcome
from common.mcp_tool_call_conn import MCPToolCallSession
from mcp.types import CallToolResult, ElicitRequest, ElicitRequestFormParams, InputRequiredResult, TextContent
from tests.support.openai_http import intercept_chat
from tests.support.registered_model import register_model


@dataclass
class HomeProbe:
    mcp_id: str
    model_name: str
    calls: list[dict[str, Any]] = field(default_factory=list)
    tools: list[dict[str, str]] = field(default_factory=list)
    clients: list[MCPToolCallSession] = field(default_factory=list)
    release: Event = field(default_factory=Event)
    started: Event = field(default_factory=Event)
    stopped: Event = field(default_factory=Event)

    def respond(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "fixture.invalid"
        body = json.loads(request.content)
        history = body["messages"]
        query = next(m["content"] for m in reversed(history) if m["role"] == "user")
        self.calls.append(body)
        assert body["stream"] and body["tools"][0]["function"]["name"] == "lookup"
        delta: dict[str, Any] = {"role": "assistant", "content": "Done: " + query}
        if query == "direct-error":
            return httpx.Response(400, json={"error": {"message": "SYNTH_HOME_direct"}})
        if history[-1]["role"] == "user" and query != "direct":
            cases = {"parallel": ["first", "second"], "mixed": ["first", "error"]}.get(query, [query])
            calls = []
            for index, case in enumerate(cases):
                args = {"case": case}
                if case != "structured":
                    args["api_key"] = "SYNTH_HOME_argument"
                function = {"name": "lookup", "arguments": json.dumps(args)}
                calls.append({"id": f"provider-{index}", "index": index, "type": "function", "function": function})
            delta.update(content=None, tool_calls=calls)
        elif query == "model-error":
            return httpx.Response(400, json={"error": {"message": "SYNTH_HOME_provider"}})
        payload = {
            "id": "home-fixture",
            "created": 1,
            "model": "home-probe",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": delta, "finish_reason": "tool_calls" if "tool_calls" in delta else "stop"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
        }
        return httpx.Response(200, text=f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n", headers={"content-type": "text/event-stream"})


@contextmanager
def setup_home(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[HomeProbe]:
    """Bind the production SDK and MCP clients to in-memory replies for one scratch owner."""
    schema = {"type": "object", "properties": {"case": {"type": "string"}, "api_key": {"type": "string"}}}
    variables = {"tools": {"lookup": {"name": "lookup", "description": "Look up one item", "inputSchema": schema}}}
    with Session(env["engine"]) as db:
        owner = env["owners"][0]
        model = register_model(db, tenant_id=owner, provider_name="OpenAI-API-Compatible", model_name="home-probe", api_key="fixture", base_url="http://fixture.invalid/v1", is_tools=True)
        probe = HomeProbe(uuid4().hex, model.id)
        db.add(MCPServer(id=probe.mcp_id, tenant_id=owner, name="Home lookup", url="https://mcp.invalid/", server_type=MCPServerType.STREAMABLE_HTTP, variables=variables))
        db.commit()

    async def serve(session: MCPToolCallSession) -> None:
        probe.clients.append(session)
        session._initialized.set()
        try:
            await session._shutdown_event.wait()
        finally:
            session._client_closed.set()

    async def call_server(session: MCPToolCallSession, operation: str, **kwargs: Any) -> CallToolResult | InputRequiredResult:
        assert operation == "tool_call" and kwargs["name"] == "lookup"
        case = kwargs["arguments"]["case"]
        if case == "needs-host":
            request = ElicitRequest(params=ElicitRequestFormParams(message="Review", requestedSchema={"type": "object", "properties": {"item": {"type": "string"}}}))
            return InputRequiredResult(inputRequests={"form": request}, requestState="SYNTH_HOME_state")
        if case == "empty-mcp":
            return CallToolResult(content=[], _meta={"trace": "SYNTH_HOME_meta"})
        if case in {"structured", "empty-object", "sensitive"}:
            result: dict[str, Any] = {"count": 0, "present": False}
            if case == "empty-object":
                result = {}
            if case == "sensitive":
                result["nested"] = {"authorization": "SYNTH_HOME_token"}
            return CallToolResult(content=[TextContent(text="SYNTH_HOME_fallback")], structuredContent=result, _meta={"trace": "SYNTH_HOME_meta"})
        if case == "first":
            await asyncio.sleep(0.08)
        if case == "slow":
            task = asyncio.current_task()
            assert task is not None
            session._inflight_tasks.add(task)
            probe.started.set()
            try:
                assert await asyncio.to_thread(probe.release.wait, 30)
            finally:
                session._inflight_tasks.discard(task)
                probe.stopped.set()
        text = "SYNTH_HOME_server" if case == "error" else "Result " + case
        return CallToolResult(content=[TextContent(type="text", text=text)], isError=case == "error", _meta={"trace": "SYNTH_HOME_meta"})

    original = MCPToolCallSession.tool_call

    def call(session: MCPToolCallSession, name: str, arguments: dict[str, Any], timeout: int) -> Any:
        active = current_tool_call()
        assert active is not None and name == "lookup"
        case = arguments["case"]
        probe.tools.append({"case": case, "call_id": active.call_id})
        if case == "exception":
            raise RuntimeError("SYNTH_HOME_exception")
        values = {"zero": 0, "false": False, "empty": "", "list": [], "null": None, "unknown": UnknownToolOutcome("SYNTH_HOME_unknown")}
        if case in values:
            return values[case]
        return original(session, name, arguments, timeout)

    try:
        # Use the real usage UPDATE via the release fixture's scratch SessionLocal.
        monkeypatch.setattr(tenant_llm_service, "async_session_factory", None)
        monkeypatch.setattr(MCPToolCallSession, "_mcp_server_loop", serve)
        monkeypatch.setattr(MCPToolCallSession, "_call_mcp_server", call_server)
        monkeypatch.setattr(MCPToolCallSession, "tool_call", call)
        intercept_chat(monkeypatch, probe.respond)
        yield probe
    finally:
        probe.release.set()
        for client in probe.clients:
            if not client._event_loop.is_closed():
                client.close_sync()
        with Session(env["engine"]) as db:
            db.execute(delete(MCPServer).where(MCPServer.id == probe.mcp_id))
            db.commit()
            assert db.get(MCPServer, probe.mcp_id) is None
