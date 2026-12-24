"""An Agent whose provider is scripted behind the real SDK and whose MCP server only counts."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from agent.component import agent_with_tools
from agent.component.llm import LLM
from api.db.services.llm_service import LLMBundle
from core.llm import chat
from tests.support.canvas_path_reset import dag_dsl
from tests.support.openai_http import intercept_chat

AGENT, END = "Agent:work", "Message:end"
Message = dict[str, Any]


def tool_calls(*calls: tuple[str, dict[str, Any] | str], number: int = 0) -> Message:
    """One reply that asks for tools. A text is sent as it is, valid or not."""
    asked = [
        {"id": f"call-{number}-{slot}", "type": "function", "function": {"name": name, "arguments": args if isinstance(args, str) else json.dumps(args)}} for slot, (name, args) in enumerate(calls)
    ]
    return {"role": "assistant", "content": None, "tool_calls": asked}


def says(text: str) -> Message:
    return {"role": "assistant", "content": text}


def rounds(messages: Iterable[Message]) -> int:
    """How many replies of this loop the model has already been shown."""
    return sum(message["role"] == "assistant" for message in messages)


@dataclass
class Controlled:
    """``reply`` gets the number of this request, counted over every process, and what it contained."""

    reply: Callable[[int, list[Message]], Message | int]
    answer: Callable[[str, dict[str, Any]], str] = lambda name, args: f"{name} read {json.dumps(args, sort_keys=True)}"
    asked: list[list[Message]] = field(default_factory=list)
    called: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)

    def respond(self, request: httpx.Request) -> httpx.Response:
        messages = json.loads(request.content)["messages"]
        self.asked.append(messages)
        reply = self.reply(len(self.asked), messages)
        if isinstance(reply, int):
            return httpx.Response(reply, json={"error": {"message": "controlled"}}, request=request)
        choice = {"index": 0, "message": reply, "finish_reason": "tool_calls" if reply.get("tool_calls") else "stop"}
        return httpx.Response(200, json={"id": "controlled", "object": "chat.completion", "created": 1, "model": "test-model", "choices": [choice]}, request=request)


class _Session:
    delegated_resource_name = None
    image_sink = None

    def __init__(self, control: Controlled, server: Any) -> None:
        self._control = control
        self._mcp_server = server

    def wait_ready(self, timeout: float = 0) -> bool:
        return True

    def tool_call(self, name: str, arguments: dict[str, Any], timeout: float = 0) -> str:
        self._control.called.append((self._mcp_server.id, name, dict(arguments)))
        return self._control.answer(name, arguments)

    async def close(self) -> None:
        return None


def configured_agent(patch: Callable[[Any, str, Any], None], model_url: str, servers: Callable[[str], Any], *, max_retries: int = 0, max_rounds: int = 5) -> None:
    """Replace what an Agent reads from the configuration tables. The model wrapper and its SDK stay real."""

    def model(self: LLM) -> tuple[Any, None]:
        if getattr(self, "chat_mdl", None) is not None:
            return self.chat_mdl, None
        bundle: Any = object.__new__(LLMBundle)
        bundle.tenant_id, bundle.llm_name, bundle.max_length, bundle.model_config = "progress-unit", "test-model", 8192, {"llm_factory": "Builtin"}
        bundle.is_tools, bundle.verbose_tool_use, bundle.trace_context, bundle.langfuse, bundle.agent_component = True, False, {}, None, True
        bundle.mdl = chat.Base("controlled", "test-model", model_url, max_retries=max_retries, max_rounds=max_rounds, retry_interval=0)
        return bundle, None

    patch(LLM, "_load_chat_model", model)
    patch(agent_with_tools, "db_connection", lambda: nullcontext(None))
    patch(agent_with_tools.MCPServerService, "get_by_id", lambda db, key: servers(key))
    patch(agent_with_tools, "resolve_mcp_credential_provider", lambda **_: None)


def controlled_agent(patch: pytest.MonkeyPatch, control: Controlled, **options: Any) -> None:
    """Also replace the provider's network and the MCP server. Nothing else."""
    intercept_chat(patch, control.respond)
    configured_agent(patch.setattr, "https://controlled.invalid/v1", lambda key: SimpleNamespace(id=key, variables={}), **options)
    patch.setattr(agent_with_tools, "MCPToolCallSession", lambda server, *_, **__: _Session(control, server))


def agent_params(tools: dict[str, tuple[str, ...]] | None = None, /, **changes: Any) -> dict[str, Any]:
    """An Agent whose tools all belong to the named MCP servers."""
    servers = [
        {"mcp_id": server, "tools": {name: {"name": name, "description": name, "inputSchema": {"type": "object", "properties": {}}} for name in names}}
        for server, names in (tools or {"mcp-a": ("look", "find")}).items()
    ]
    return {"llm_id": "controlled", "sys_prompt": "synthetic system", "prompts": [{"role": "user", "content": "{sys.query}"}], "tools": [], "mcp": servers, "max_retries": 0, "cite": False} | changes


def agent_dsl(tools: dict[str, tuple[str, ...]] | None = None, /, **changes: Any) -> dict[str, Any]:
    dsl = dag_dsl({"begin": [AGENT], AGENT: [END], END: []})
    dsl["components"][AGENT]["obj"]["params"] = agent_params(tools, **changes)
    dsl["components"][END]["obj"]["params"]["content"] = [f"answer: {{{AGENT}@content}}"]
    return dsl
