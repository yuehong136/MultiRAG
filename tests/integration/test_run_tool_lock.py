"""No entry of the platform except a reliable run carries out a declared action.

The API, its Agents and the MCP client are real, and so is the server that
counts. Only the model is scripted. Every entry is first shown to reach the
server while nothing is declared.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from api.channel_execution.executors import SqlAlchemyCanvasTargetDriver
from api.channel_execution.models import ExecutionTargetRef
from api.db.db_models import APIToken, MCPServer
from api.db.run_models import RunCommand
from api.identity.run_context import RunContext
from api.run_platform.tools import ToolPolicy, Tools
from common.app_config import RunPlatformConfig, get_app_config
from common.constants import MCPServerType
from common.mcp_outbound import service_address
from tests.compat.mcp.loopback_transport import fixture_destinations
from tests.support.agent_turns import AGENT, agent_dsl, configured_agent
from tests.support.agent_update_release import release_api as release_api
from tests.support.agent_update_release import update
from tests.support.model_http import admit_model
from tests.support.registered_model import register_model
from tests.support.run_bench import working
from tests.support.run_lab import lab, pay
from tests.support.run_outside import Outside, outside, question

pytestmark = pytest.mark.integration

Env = dict[str, Any]
_ACTION = {"account": "bank-1", "operation": "pay", "lookup": "status", "reference": "number", "key": ["order"], "approval": True}


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Outside]:
    with outside(tmp_path_factory.mktemp("lock") / "outside") as value:
        yield value


def _ask(order: str) -> str:
    """The model asks for this payment and then stops."""
    return question([pay(order)])


def _post(env: Env, path: str, body: dict[str, Any], **headers: str) -> str:
    answer = env["client"].post(env["base"] + path, json=body, headers=headers, timeout=30)
    assert answer.status_code == 200, answer.text
    return str(answer.text)


def _draft(env: Env, order: str) -> str:
    return _post(env, "/api/v1/agents/chat/completions", {"agent_id": env["agent"], "query": _ask(order), "stream": True})


def _explore(env: Env, order: str) -> str:
    return _post(env, "/api/v1/agents/chat/completions", {"agent_id": env["agent"], "query": _ask(order), "release": True})


def _compatible(env: Env, order: str) -> str:
    body = {"agent_id": env["agent"], "openai-compatible": True, "release": True, "messages": [{"role": "user", "content": _ask(order)}]}
    return _post(env, "/api/v1/agents/chat/completions", body)


def _share(env: Env, order: str) -> str:
    return _post(env, f"/api/v1/agentbots/{env['agent']}/completions", {"question": _ask(order), "query": _ask(order), "stream": False}, Authorization=f"Bearer {env['beta']}")


def _webhook(env: Env, order: str) -> str:
    return _post(env, f"/api/v1/agents/{env['hook']}/webhook", {"order": order})


def _debug(env: Env, order: str) -> str:
    return _post(env, f"/api/v1/agents/{env['agent']}/components/{AGENT}/debug", {"params": {"sys.query": {"value": _ask(order)}}})


def _mcp_test(env: Env, order: str) -> str:
    return _post(env, f"/api/v1/mcp/servers/{env['server']}/tools/pay/test", {"arguments": {"order": order, "amount": 100}})


def _home(env: Env, order: str) -> str:
    return _post(env, "/v1/llm/enhanced_chat_sse", {"llm_name": env["model"], "mcp_ids": [env["server"]], "messages": [{"role": "user", "content": _ask(order)}], "stream": False})


def _channel(env: Env, order: str) -> str:
    owner = env["owners"][0]

    async def send() -> str:
        engine = create_async_engine(env["engine"].url, poolclass=NullPool)
        try:
            async with AsyncSession(engine, expire_on_commit=False) as db:
                target = ExecutionTargetRef(target_type="multirag.canvas_agent", target_id=env["agent"], revision_id="rev-1")
                context = RunContext(tenant_id=owner, agent_id=env["agent"], agent_revision_id="rev-1")
                frames = SqlAlchemyCanvasTargetDriver(db).stream(tenant_id=owner, target=target, question=_ask(order), session_id=None, run_context=context)
                return "".join([str(frame) async for frame in frames])
        finally:
            await engine.dispose()

    return asyncio.run(send())


ENTRIES: dict[str, Callable[[Env, str], str]] = {
    "draft": _draft,
    "explore": _explore,
    "compatible": _compatible,
    "share": _share,
    "webhook": _webhook,
    "debug": _debug,
    "mcp test": _mcp_test,
    "home": _home,
    "channel": _channel,
}


@pytest.fixture
def env(release_api: Env, world: Outside, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    env, owner, server = release_api, release_api["owners"][0], uuid4().hex
    schema = {"pay": {"name": "pay", "description": "pay", "inputSchema": {"type": "object", "properties": {"order": {"type": "string"}, "amount": {"type": "integer"}}}}}
    row = {"id": server, "name": "bank", "url": world.servers["bank"], "server_type": MCPServerType.STREAMABLE_HTTP.value, "variables": {"tools": schema}, "headers": {}}
    with Session(env["engine"]) as db:
        model = register_model(db, tenant_id=owner, provider_name="OpenAI-API-Compatible", model_name="lock-model", api_key="fixture", base_url=world.model, is_tools=True)
        db.add(MCPServer(tenant_id=owner, **row))
        beta = uuid4().hex
        db.execute(sa.update(APIToken).where(APIToken.token == env["keys"][0]).values(beta=beta))
        env |= {"server": server, "beta": beta, "model": model.id}
        db.commit()
    configured_agent(monkeypatch.setattr, world.model, lambda key: MCPServer(tenant_id=owner, **row))
    admit_model(monkeypatch.setattr, world.model)
    # A webhook does not hand its text to the Agent, so this one always asks for the same payment.
    hook = agent_dsl({server: ("pay",)}, prompts=[{"role": "user", "content": _ask("A-hook")}])
    for name, dsl in (("agent", agent_dsl({server: ("pay",)})), ("hook", hook)):
        if name == "hook":
            dsl["components"]["begin"]["obj"]["params"] |= {"mode": "Webhook", "execution_mode": "Streaming", "methods": ["POST"], "security": {"auth_type": "none", "allow_anonymous": True}}
        made = env["client"].post(f"{env['base']}/api/v1/agents", json={"title": name, "dsl": dsl}, timeout=30).json()
        assert made["retcode"] == 0, made
        env[name] = made["data"]["id"]
        update(env, env[name], {"release": True})
    try:
        with fixture_destinations([world.servers["bank"]]):
            yield env
    finally:
        with Session(env["engine"]) as db:
            db.execute(sa.delete(MCPServer).where(MCPServer.id == server))
            db.commit()


@pytest.mark.parametrize("entry", ENTRIES)
def test_no_other_entry_carries_out_a_declared_action(env: Env, world: Outside, monkeypatch: pytest.MonkeyPatch, entry: str) -> None:
    whole, place = get_app_config(), world.servers["bank"]

    def declare(*tools: dict[str, Any]) -> None:
        # The pilot itself is off. That does not open the lock.
        section = RunPlatformConfig.model_validate({"tools": list(tools)})
        monkeypatch.setattr("common.mcp_tool_call_conn.get_app_config", lambda: whole.model_copy(update={"run_platform": section}))

    def seen(file: str) -> int:
        return len(world.records(file))

    def attempt() -> tuple[int, int, str]:
        received, effects = seen("received"), seen("effects")
        text = ENTRIES[entry](env, "A-" + uuid4().hex[:8])
        return seen("received") - received, seen("effects") - effects, text

    declare()
    received, effects, text = attempt()
    assert (received, effects) == (1, 1), text
    # Only what is declared to act is kept back. The same tool declared as a read stays open to everyone.
    declare({"server_id": env["server"], "url": place, "tool": "pay"})
    assert attempt()[:2] == (1, 1)
    # By its ID after it has moved, and at its address under another ID.
    for server, url in ((env["server"], "http://elsewhere.invalid/mcp"), ("another", place + "/")):
        declare({"server_id": server, "url": url, "tool": "pay", "action": _ACTION})
        received, effects, text = attempt()
        assert (received, effects) == (0, 0)
        if entry == "mcp test":
            assert "can only be carried out by a reliable run" in text


def test_a_reliable_run_follows_its_server_only_to_the_declared_place(tmp_path: Path, postgres_service: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The owner of a server can change its address at any time, also between two steps of a Run."""
    with lab(tmp_path, Tools([])) as shared, shared.connected(monkeypatch):
        b, place = shared.b, shared.world.servers["mcp-a"]
        b.tools = Tools([ToolPolicy("mcp-a", "look", "read", "reusable", address=service_address(place))])
        b.serve({"mcp-a": place})
        shared.target = b.canvas(working({"mcp-a": ("look",)}))

        def looks() -> int:
            return sum(record.get("tool") == "look" for record in shared.world.records("received"))

        assert shared.execute(shared.start([("look", {"n": 1})])) == "finished" and looks() == 1
        waiting = shared.ready([("look", {"n": 2})])
        b.serve({"mcp-a": "http://elsewhere.invalid/mcp"})
        assert shared.execute(shared.take(waiting)) == "GraphRefused"
        # The graph is checked again before a Run starts.
        with pytest.raises(Exception, match="RUN_OPERATION_UNSUPPORTED"):
            shared.ready([("look", {"n": 3})])
        # A session that was opened somewhere else after that check is measured as well. The model is told.
        b.serve({"mcp-a": place})
        moved = SimpleNamespace(id="mcp-a", name="mcp-a", url=shared.world.servers["mcp-b"], server_type=MCPServerType.STREAMABLE_HTTP, headers={}, variables={})
        configured_agent(monkeypatch.setattr, shared.world.model, lambda key: moved)
        assert shared.execute(shared.heir(waiting)) == "finished" and looks() == 1
        assert [result.kind for result in shared.told(waiting).values()] == ["refused"]
        with b.engine.connect() as reader:
            assert reader.scalar(sa.select(sa.func.count()).select_from(RunCommand)) == 0
