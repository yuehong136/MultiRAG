"""Current-turn images choose a declared capability without losing tools or clients."""

import asyncio
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from sqlalchemy.orm import Session

from agent.canvas import Canvas
from agent.component import agent_with_tools, llm
from api.db.services.llm_service import LLMBundle
from api.db.services.tenant_llm_service import TenantLangfuseService, TenantLLMService
from core.utils.redis_conn import REDIS_CONN

IMAGE = "data:image/png;base64,aW1hZ2U="


class Provider:
    def __init__(self, capability: str, options: dict[str, Any]) -> None:
        self.capability = capability
        self.options = options
        self.is_tools = False
        self.session: Any = None
        self.metadata: list[dict[str, Any]] = []
        self.calls: list[dict[str, Any]] = []
        self.closed = 0

    def bind_tools(self, session: Any, metadata: list[dict[str, Any]]) -> None:
        self.is_tools, self.session, self.metadata = True, session, metadata

    async def async_chat(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> tuple[str, int]:
        assert not self.closed
        self.calls.append({"tools": False, **kwargs})
        return "answer", 0

    async def async_chat_with_tools(self, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> tuple[str, int]:
        assert not self.closed and self.session is not None and self.metadata
        self.calls.append({"tools": True, **kwargs})
        assert await self.session.tool_call_async(self.metadata[0]["function"]["name"], {"value": "called"}) == "called"
        return "answer", 0

    async def aclose(self) -> None:
        self.closed += 1


class Tool:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def get_meta(self) -> dict[str, Any]:
        return {"type": "function", "function": {"name": "echo", "description": "Fixture echo", "parameters": {"type": "object", "properties": {"value": {"type": "string"}}}}}

    async def invoke_async(self, value: str) -> str:
        self.calls.append(value)
        return value


@pytest.fixture
def model_env(monkeypatch: pytest.MonkeyPatch, db: Session) -> Iterator[dict[str, Any]]:
    env: dict[str, Any] = {"types": ["chat", "image2text"], "providers": [], "canvases": [], "tool": Tool(), "denied": False}

    @contextmanager
    def model_db() -> Iterator[Session]:
        yield db

    def capabilities(session: Session, owner: str, reference: str) -> list[str]:
        assert session is db and owner == "routing-owner" and reference == "71"
        if env["denied"]:
            raise LookupError("Tenant model not found")
        return env["types"]

    def configuration(session: Session, owner: str, capability: str, reference: str) -> dict[str, Any]:
        assert capability in capabilities(session, owner, reference)
        return {"id": 71, "tenant_id": owner, "llm_factory": "Fixture", "llm_name": "model", "mdl_type": capability, "api_key": "fixture", "is_tools": True, "max_tokens": 4096}

    def provider(cls: type[TenantLLMService], session: Session, owner: str, config: dict[str, Any], **kwargs: Any) -> Provider:
        value = Provider(config["mdl_type"], kwargs)
        env["providers"].append(value)
        return value

    monkeypatch.setattr(llm, "db_connection", model_db)
    monkeypatch.setattr(llm, "resolve_model_type", capabilities)
    monkeypatch.setattr(llm, "get_model_config_by_type_and_name", configuration)
    monkeypatch.setattr(TenantLLMService, "model_instance", classmethod(provider))
    monkeypatch.setattr(TenantLangfuseService, "filter_by_tenant", classmethod(lambda *_args, **_kwargs: None))
    restore_tool = agent_with_tools.Agent._load_tool_obj
    monkeypatch.setattr(agent_with_tools.Agent, "_load_tool_obj", lambda node, spec: env["tool"] if spec["component_name"] == "Fixture" else restore_tool(node, spec))
    monkeypatch.setattr(Canvas, "is_canceled", lambda _self: False)
    monkeypatch.setattr(Canvas, "tool_use_callback", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *_args: None)
    yield env
    for canvas in env["canvases"]:
        canvas._thread_pool.shutdown(wait=True)


def load(env: dict[str, Any], kind: str, tools: list[dict[str, Any]] | None = None) -> tuple[Canvas, llm.LLM]:
    params: dict[str, Any] = {
        "llm_id": "71",
        "sys_prompt": "system",
        "prompts": [{"role": "user", "content": "{sys.query}"}],
        "visual_files_var": "sys.visual_files",
        "cite": False,
        "max_retries": 0,
        "delay_after_error": 0.25,
    }
    if kind == "Agent":
        params.update(tools=tools if tools is not None else [{"component_name": "Fixture", "params": {}}], max_rounds=3)
    canvas = Canvas(
        json.dumps(
            {
                "components": {
                    "begin": {"obj": {"component_name": "Begin", "params": {"prologue": ""}}, "upstream": [], "downstream": ["node"]},
                    "node": {"obj": {"component_name": kind, "params": params}, "upstream": ["begin"], "downstream": []},
                },
                "path": [],
                "history": [],
                "retrieval": [],
            }
        ),
        tenant_id="routing-owner",
    )
    env["canvases"].append(canvas)
    return canvas, canvas.get_component_obj("node")


async def run(canvas: Canvas, images: list[str]) -> None:
    canvas.globals["sys.visual_files"] = images
    events = [event async for event in canvas.run(query="question")]
    assert events[-1]["event"] == "workflow_finished" and not canvas.error


@pytest.mark.parametrize("kind", ["LLM", "Agent"])
@pytest.mark.parametrize("capabilities", [["chat"], ["image2text"], ["image2text", "chat"]], ids=["chat-only", "vision-only", "multi"])
async def test_real_invoke_routes_each_turn_reuses_bundle_and_preserves_tool_options(model_env: dict[str, Any], kind: str, capabilities: list[str]) -> None:
    env = model_env
    env["types"] = capabilities
    canvas, component = load(env, kind)
    try:
        await run(canvas, [IMAGE, IMAGE])
        selected = "image2text" if "image2text" in capabilities else "chat"
        first = component.chat_mdl
        assert first.llm_type == selected and first.db is None
        assert first.mdl.calls == [{"tools": kind == "Agent", "images": [IMAGE]}]
        await run(canvas, [IMAGE])
        assert component.chat_mdl is first and len(first.mdl.calls) == 2
        await run(canvas, [])
        final = component.chat_mdl
        assert final.llm_type == ("chat" if "chat" in capabilities else "image2text")
        assert final.mdl.calls[-1] == {"tools": kind == "Agent"}
        assert component.imgs == []
        expected_builds = 3 if len(capabilities) > 1 else 1
        assert len(env["providers"]) == expected_builds
        assert all(provider.closed == (provider is not final.mdl) for provider in env["providers"])
        if kind == "Agent":
            assert env["tool"].calls == ["called"] * 3
            for provider in env["providers"]:
                assert provider.options["max_rounds"] == 3
                assert provider.options["verbose_tool_use"] is False
                assert provider.options["max_retries"] == 0 and provider.options["retry_interval"] == 0.25
    finally:
        if component.chat_mdl is not None:
            await component.chat_mdl.aclose()


@pytest.mark.parametrize("kind", ["LLM", "Agent"])
async def test_revoked_registration_fails_before_any_provider_or_tool_call(model_env: dict[str, Any], kind: str) -> None:
    canvas, component = load(model_env, kind)
    model_env["denied"] = True
    try:
        canvas.globals["sys.visual_files"] = []
        [event async for event in canvas.run(query="question")]
        assert canvas.error
        assert all(not provider.calls for provider in model_env["providers"])
        assert model_env["tool"].calls == []
    finally:
        if component.chat_mdl is not None:
            await component.chat_mdl.aclose()


def test_thoughts_does_not_reconstruct_or_switch_model(model_env: dict[str, Any]) -> None:
    canvas, component = load(model_env, "LLM")
    canvas.globals.update({"sys.query": "question", "sys.visual_files": [IMAGE]})
    initial = component.chat_mdl
    component.thoughts()
    component.thoughts()
    assert component.chat_mdl is initial and len(model_env["providers"]) == 1


async def test_cancelled_model_switch_finishes_construction_and_closes_old_bundle(model_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    _canvas, component = load(model_env, "LLM")
    previous = component.chat_mdl
    component.imgs = [IMAGE]
    started, resume = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def build(*args: Any, **kwargs: Any) -> LLMBundle:
        value = LLMBundle(*args, **kwargs)
        loop.call_soon_threadsafe(started.set)
        assert resume.wait(timeout=3)
        return value

    monkeypatch.setattr(llm, "LLMBundle", build)
    task = asyncio.create_task(component._prepare_chat_model())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        await asyncio.sleep(0)
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert component.chat_mdl is not previous and previous._provider_closed
        assert [provider.closed for provider in model_env["providers"]] == [1, 0]
    finally:
        resume.set()
        await asyncio.gather(task, return_exceptions=True)
        await component.chat_mdl.aclose()


@pytest.mark.parametrize("kind", ["LLM", "Agent"])
async def test_canvas_recovers_next_turn_after_provider_close_failure(model_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    canvas, component = load(model_env, kind)
    previous = component.chat_mdl
    close = previous.mdl.aclose

    async def failed_close() -> None:
        await close()
        raise RuntimeError("close failed")

    # Exercise the real bundle's ExceptionGroup and closed-state handling,
    # rather than replacing LLMBundle.aclose or re-entering a private helper.
    monkeypatch.setattr(previous.mdl, "aclose", failed_close)
    canvas.globals["sys.visual_files"] = [IMAGE]
    try:
        [event async for event in canvas.run(query="first turn")]
        assert "Failed to close owned model resources" in canvas.error
        assert component.error() == canvas.error
        assert previous._provider_closed and component.chat_mdl is None
        assert [provider.closed for provider in model_env["providers"]] == [1, 1]
        assert all(not provider.calls for provider in model_env["providers"])
        assert model_env["tool"].calls == []

        await run(canvas, [IMAGE])
        recovered = component.chat_mdl
        assert recovered is not previous and not recovered._provider_closed
        assert recovered.llm_type == "image2text" and recovered.db is None
        assert recovered.mdl.calls == [{"tools": kind == "Agent", "images": [IMAGE]}]
        assert component.output("content") == "answer"
        assert component.error() is None
        assert [provider.closed for provider in model_env["providers"]] == [1, 1, 0]
        if kind == "Agent":
            assert recovered.mdl.session is component.toolcall_session
            assert recovered.mdl.options["max_rounds"] == 3 and recovered.verbose_tool_use is False
            assert model_env["tool"].calls == ["called"]

        await run(canvas, [])
        assert recovered._provider_closed and recovered.mdl.closed == 1
        assert component.chat_mdl.llm_type == "chat" and component.chat_mdl is not previous
        assert component.chat_mdl.mdl.calls == [{"tools": kind == "Agent"}]
        assert model_env["tool"].calls == (["called", "called"] if kind == "Agent" else [])
    finally:
        if component.chat_mdl is not None:
            await component.chat_mdl.aclose()


async def test_tool_binding_failure_closes_new_bundle_and_keeps_previous(model_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    _canvas, component = load(model_env, "Agent")
    previous = component.chat_mdl

    def failed_bind(bundle: LLMBundle) -> None:
        raise ValueError("tool binding failed")

    monkeypatch.setattr(component, "_configure_chat_model", failed_bind)
    component.imgs = [IMAGE]
    try:
        with pytest.raises(ValueError, match="tool binding failed"):
            await component._prepare_chat_model()
        assert component.chat_mdl is previous
        assert [provider.closed for provider in model_env["providers"]] == [0, 1]
        assert all(not provider.calls for provider in model_env["providers"])
    finally:
        await previous.aclose()


def child_tool(name: str = "", **kwargs: Any) -> dict[str, Any]:
    return {"component_name": "Agent", "params": {"llm_id": "71", "sys_prompt": "Work on one request.", "description": "from parameters", "message_history_window_size": 0}, "name": name, **kwargs}


async def test_child_function_aliases_keep_metadata_and_select_the_bound_child(model_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    specs = [
        {"component_name": "Fixture", "params": {}},
        child_tool("Agent"),
        child_tool("展示名", function_name="echo_0", description="explicit"),
        child_tool("你好"),
        child_tool("世界"),
        child_tool("3rd child"),
        child_tool(id="Agent:foo", component_name=" agENT "),
        child_tool(function_name="o" * 80),
        child_tool(function_name="o" * 80),
    ]
    configured = json.dumps(specs)
    canvas, parent = load(model_env, "Agent", specs)
    assert isinstance(parent, agent_with_tools.Agent)
    expected = ["echo_0", "Agent_1", "echo_0_2", "agent", "agent_2", "agent_3rd_child", "Agent_foo", "o" * 64, "o" * 62 + "_2"]
    assert list(parent.tools) == expected and json.dumps(specs) == configured
    meta = [m["function"] for m in parent.chat_mdl.mdl.metadata]
    assert [item["name"] for item in meta] == expected
    assert [item["description"] for item in meta[1:3]] == ["from parameters", "explicit"]
    assert set(meta[1]["parameters"]["required"]) == {"reasoning", "context", "user_prompt"}
    assert parent._param.max_rounds == 3
    for name in expected[1:]:
        child = parent.tools[name]
        assert child._param.max_rounds == 5 and child._param.message_history_window_size == 0
        assert await parent.toolcall_session.tool_call_async(name, {"user_prompt": "only this one"}) == "answer"
        assert len(child.chat_mdl.mdl.calls) == 1
    assert not model_env["tool"].calls
    assert not canvas.error


async def test_child_orders_are_literal_isolated_and_bound_to_the_registered_model(model_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    received = []

    async def echo(self: Provider, system: str, history: list[dict[str, Any]], gen_conf: dict[str, Any], **kwargs: Any) -> tuple[str, int]:
        text = history[-1]["content"]
        received.append(text)
        await asyncio.sleep(0)
        if text == "cancel":
            raise asyncio.CancelledError
        if text == "failure":
            return "**ERROR**: private diagnostics", 0
        return text, 0

    monkeypatch.setattr(Provider, "async_chat", echo)
    canvas, parent = load(model_env, "Agent", [child_tool("Agent")])
    canvas.globals["sys.query"] = "private query"
    assert isinstance(parent, agent_with_tools.Agent)
    child = parent.tools["Agent_0"]
    before = child._param.prompts

    async def call(**args: Any) -> Any:
        return await parent.toolcall_session.tool_call_async("Agent_0", args)

    literal = '{"artifacts":["sample"]}'
    tasks = [call(user_prompt="line\n{sys.query}", context="facts {sys.query}", reasoning="why"), call(user_prompt=literal)]
    ordered, plain = await asyncio.gather(*tasks)
    assert ordered.strip() == "REASONING:\nwhy\n\nCONTEXT:\nfacts {sys.query}\n\nQUERY:\nline\n{sys.query}"
    assert plain == literal and len(received) == 2
    assert child._param.prompts == before
    for invalid in (
        {},
        {"user_prompt": " "},
        {"user_prompt": "This is the order you need to send to the agent."},
        {"user_prompt": "query", "llm_id": "another"},
        {"user_prompt": "query", "context": None},
        {"user_prompt": "query", "reasoning": []},
        {"user_prompt": "query", "api_key": "override"},
    ):
        answer = await call(**invalid)
        assert answer and "invalid child Agent order" in str(answer)
    assert len(received) == 2
    failed = await call(user_prompt="failure")
    assert failed and "private diagnostics" not in str(failed) and literal not in str(failed)
    assert child.output("content") is None
    with pytest.raises(asyncio.CancelledError):
        await call(user_prompt="cancel")
    assert child._param.prompts == before and await call(user_prompt="after") == "after"


def test_agent_nesting_is_bounded_before_recursive_model_dispatch(model_env: dict[str, Any]) -> None:
    tool = child_tool("Agent")
    for _ in range(7):
        parent = child_tool("Agent")
        parent["params"]["tools"] = [tool]
        tool = parent
    load(model_env, "Agent", [tool])
    another = child_tool("Agent")
    another["params"]["tools"] = [tool]
    with pytest.raises(ValueError, match="nesting limit"):
        load(model_env, "Agent", [another])
    assert not any(p.calls for p in model_env["providers"])
