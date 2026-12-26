"""What the configuration opens, who may still call an action, and which pages may ask."""

from __future__ import annotations

import ast
import base64
import secrets
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from api.db import db_models
from api.run_platform import assembly
from api.run_platform.assembly import PilotMiddleware, create_pilot, declared_tools, generation_of
from api.run_platform.preflight import GraphRefused, check_graph, mentioned_servers
from common.app_config import AppConfigError, RedisConfig, RunPlatformConfig
from common.exceptions import ToolError
from common.mcp_outbound import service_address
from tests.support.agent_turns import agent_dsl
from tests.support.mcp_session import bare_session

BANK = "http://bank.internal:9000/mcp"
ACTION: dict[str, Any] = {"account": "bank-1", "operation": "pay", "lookup": "status", "reference": "number", "key": ["order"], "approval": True}


def secret() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()


def tool(name: str = "pay", server: str = "bank", url: str = BANK, *, action: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"server_id": server, "url": url, "tool": name, "action": ACTION if action is None else action}


def look(server: str = "bank", url: str = BANK) -> dict[str, Any]:
    return {"server_id": server, "url": url, "tool": "look"}


def config(**changes: Any) -> RunPlatformConfig:
    return RunPlatformConfig.model_validate({"enabled": True, "generation": "pilot-1", "active_key_id": "k1", "keyring": {"k1": secret()}} | changes)


@pytest.mark.parametrize(
    "url",
    [
        "http://Bank.Internal/mcp",
        "https://bank.internal:443/mcp/",
        "http://user:pass@bank.internal:80/a/../mcp?key=1#part",
        " http://bank.internal./%6Dcp ",
        "http://bank.internal//mcp",
    ],
)
def test_other_spellings_of_one_server_are_equal(url: str) -> None:
    assert service_address(url) == service_address("http://bank.internal/mcp")


@pytest.mark.parametrize("url", ["http://bank.internal:9001/mcp", "http://bank.internal/mcp2", "http://bank2.internal/mcp", "http://bank.internal/MCP"])
def test_another_place_is_another_server(url: str) -> None:
    assert service_address(url) != service_address("http://bank.internal/mcp")


@pytest.mark.parametrize("url", ["", "bank.internal/mcp", "stdio://bank", "http://", "http://bank:port/mcp"])
def test_a_place_that_cannot_be_reached_has_no_address(url: str) -> None:
    with pytest.raises(ValueError):
        service_address(url)


@pytest.mark.parametrize(
    "changes",
    [
        {"generation": ""},
        {"keyring": {}},
        {"active_key_id": "k2"},
        {"keyring": {"k1": base64.urlsafe_b64encode(b"short").decode()}},
        {"keyring": {"k1": "not base64 at all !"}},
        {"tools": [tool(action=ACTION | {"approval": False})]},
        {"tools": [tool(action={name: value for name, value in ACTION.items() if name != "approval"})]},
        {"tools": [tool(action={name: value for name, value in ACTION.items() if name != "lookup"})]},
        {"tools": [tool(action=ACTION | {"key_argument": "request"})]},
        {"tools": [tool(action=ACTION | {"key": []})]},
        {"tools": [tool(), look() | {"tool": "pay"}]},
        {"tools": [tool(url="bank.internal")]},
        {"tool": []},
    ],
)
def test_an_incomplete_configuration_stops_the_start(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        config(**changes)


def test_a_refused_configuration_does_not_print_its_secrets() -> None:
    value = secret()
    with pytest.raises(ValidationError) as caught:
        config(keyring={"k1": value, "k2": value})
    assert value not in str(caught.value) and value not in repr(config(keyring={"k1": value}))


def test_nothing_is_on_by_default() -> None:
    default = RunPlatformConfig()
    assert not default.enabled and not default.reserves("bank", BANK, "pay")
    with pytest.raises(AppConfigError):
        generation_of(default)
    assert RunPlatformConfig.model_validate({"agents": None, "tools": "", "keyring": None}) == default


def test_the_lock_follows_the_server_and_stays_when_the_pilot_is_off() -> None:
    off = config(enabled=False, tools=[tool(), look()])
    assert off.reserves("bank", BANK, "pay")
    # Another ID for the same place, and another place under the same ID.
    assert off.reserves("copy", "https://BANK.internal:9000/mcp/", "pay") and off.reserves("bank", "http://elsewhere/mcp", "pay")
    assert not off.reserves("bank", BANK, "look") and not off.reserves("other", "http://elsewhere/mcp", "pay")
    assert not off.reserves("copy", "not a url", "pay")


class _Wired:
    def __init__(self) -> None:
        self.called: list[tuple[str, Any]] = []

    async def call_tool(self, name: str, arguments: Any, **_: Any) -> str:
        self.called.append((name, arguments))
        return "answer"


async def test_a_reserved_action_does_not_leave_a_session(monkeypatch: pytest.MonkeyPatch) -> None:
    session, wired = bare_session(), _Wired()
    session._client = SimpleNamespace(session=wired)
    session._initialized.set()
    declared = config(tools=[tool(url=session.server_url), look(url=session.server_url)])
    monkeypatch.setattr("common.mcp_tool_call_conn.get_app_config", lambda: SimpleNamespace(run_platform=declared))

    async def call(name: str) -> Any:
        return await session._call_mcp_server("tool_call", request_timeout=5, name=name, arguments={"order": "A-1"})

    with pytest.raises(ToolError) as caught:
        await call("pay")
    assert caught.value.code == "action_reserved" and wired.called == []
    assert await call("look") == "answer" and [name for name, _ in wired.called] == ["look"]


def test_every_tool_call_of_the_platform_leaves_through_the_lock() -> None:
    """A second way out would not be locked. A merge from upstream must not add one unseen."""
    root = Path(__file__).resolve().parents[2]
    # These two talk to the worker that renders pictures for this platform, never to the MCP server of a user.
    internal = {"agent/sandbox/production/broker.py", "agent/sandbox/production/lab.py"}
    found: dict[str, int] = {}
    for folder in ("agent", "api", "common", "core", "memory", "workflow", "workflow_v2"):
        for path in (root / folder).rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            if ".call_tool(" in source and (name := path.relative_to(root).as_posix()) not in internal:
                found[name] = source.count(".call_tool(")
    assert found == {"common/mcp_tool_call_conn.py": 2}
    tree = ast.parse((root / "common/mcp_tool_call_conn.py").read_text(encoding="utf-8"))
    guarded = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "_leave"]
    assert sum(ast.dump(node).count("attr='call_tool'") for node in guarded) == 2


def test_the_configured_declarations_are_tied_to_their_place() -> None:
    tools = declared_tools(config(tools=[tool(), look()]))
    # Nobody can approve yet, so an action cannot be used at all.
    assert tools.find("bank", "pay", BANK) is None
    found = tools.find("bank", "look", "https://bank.internal:9000/mcp/")
    assert found is not None and found == tools.find("bank", "look")
    assert tools.find("bank", "look", "http://elsewhere/mcp") is None and tools.find("bank", "look", "") is None
    moved = declared_tools(config(tools=[look(url="http://elsewhere/mcp")])).find("bank", "look")
    assert moved is not None and moved.revision != found.revision


def test_a_graph_is_refused_once_its_server_has_moved() -> None:
    tools, graph = declared_tools(config(tools=[look()])), agent_dsl({"bank": ("look",)})
    assert mentioned_servers(graph) == {"bank"}
    check_graph(graph, tools, {"bank": BANK})
    for urls in ({"bank": "http://elsewhere/mcp"}, {}):
        with pytest.raises(GraphRefused) as caught:
            check_graph(graph, tools, urls)
        assert caught.value.details["reason"] == "tool_not_declared"


def _configured(monkeypatch: pytest.MonkeyPatch, value: RunPlatformConfig) -> None:
    monkeypatch.setattr(assembly, "get_app_config", lambda: SimpleNamespace(run_platform=value, redis=RedisConfig(host="127.0.0.1:9")))
    monkeypatch.setattr(db_models, "async_session_factory", async_sessionmaker())


def test_the_pilot_has_two_keys_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = assembly._material(b"a" * 32), assembly._material(b"b" * 32)
    assert len({first.mac_key, second.mac_key, b"a" * 32, b"b" * 32}) == 4
    assert assembly._material(b"a" * 32).box.decrypt(first.box.encrypt(b"x")) == b"x"
    _configured(monkeypatch, config(enabled=False))
    assert create_pilot() is None
    _configured(monkeypatch, config())
    monkeypatch.setattr(db_models, "async_session_factory", None)
    with pytest.raises(AppConfigError):
        create_pilot()


def test_the_pilot_answers_outside_the_general_cors(monkeypatch: pytest.MonkeyPatch) -> None:
    _configured(monkeypatch, config())
    pilot = create_pilot()
    assert pilot is not None
    main = Starlette(routes=[Route("/{rest:path}", lambda request: PlainTextResponse("main"), methods=["GET", "POST"])])
    main.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
    main.add_middleware(PilotMiddleware, pilot=pilot)
    with TestClient(main, raise_server_exceptions=False) as client:
        foreign = {"Origin": "https://elsewhere.invalid"}
        assert client.get("/api/v1/agents", headers=foreign).headers["access-control-allow-origin"] == "*"
        assert client.get("/api/v2/runsheet").text == "main"
        for method, path in (("POST", "/api/v2/runs"), ("GET", "/api/v2/runs/run1"), ("OPTIONS", "/api/v2/runs"), ("GET", "/api/v2/runs/a/b/c")):
            answer = client.request(method, path, headers=foreign | {"Access-Control-Request-Method": "POST"})
            assert answer.status_code >= 400 and answer.text != "main"
            assert not [name for name in answer.headers if name.startswith("access-control-")]
