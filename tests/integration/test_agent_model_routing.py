"""Real model registrations, Canvas invokes, chat/CV classes and controlled SDKs."""

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import litellm
import pytest
from sqlalchemy import delete, select
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from sqlalchemy.orm import Session

from agent.canvas import Canvas
from agent.component import agent_with_tools, llm
from api.db.db_models import TenantModel, TenantModelInstance, TenantModelProvider
from api.db.model_contract import MODEL_TYPE_BITS
from api.db.services import tenant_llm_service
from core.llm import CvModel
from core.llm.chat import LiteLLMBase
from core.utils.redis_conn import REDIS_CONN
from tests.support.openai_http import intercept_chat
from tests.support.registered_model import register_model
from tests.support.resource_journal import ResourceJournal

IMAGE = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aXioAAAAASUVORK5CYII="


class Tool:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def get_meta(self) -> dict[str, Any]:
        return {"type": "function", "function": {"name": "echo", "description": "Controlled echo", "parameters": {"type": "object", "properties": {"value": {"type": "string"}}}}}

    async def invoke_async(self, value: str) -> str:
        self.calls.append(value)
        return value


@pytest.fixture
async def routing(bootstrapped_engine: Engine, bootstrapped_async_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, Any]]:
    engine, owner = bootstrapped_engine, uuid4().hex
    journal = ResourceJournal("agent-model-routing")
    journal.event("reserve-sql-rows", database=engine.url.database, owner=owner)
    with Session(engine) as writer:
        row = register_model(
            writer,
            tenant_id=owner,
            provider_name="OpenAI",
            model_name="routing-fixture",
            model_types=("chat", "image2text"),
            instance_name="controlled",
            api_key="fixture",
            base_url="http://fixture.invalid/v1",
            is_tools=True,
        )
        identifier, provider_id, instance_id = row.id, row.provider_id, row.instance_id
        writer.commit()
    with Session(engine) as reader:
        assert reader.get(TenantModel, identifier).model_types == ["chat", "image2text"]
        assert reader.get(TenantModelProvider, provider_id).tenant_id == owner

    @contextmanager
    def scratch_session() -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    monkeypatch.setattr(llm, "db_connection", scratch_session)
    monkeypatch.setattr(tenant_llm_service, "db_connection", scratch_session)
    monkeypatch.setattr(tenant_llm_service, "async_session_factory", async_sessionmaker(bootstrapped_async_engine, expire_on_commit=False))
    monkeypatch.setattr(Canvas, "is_canceled", lambda _self: False)
    monkeypatch.setattr(Canvas, "tool_use_callback", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *_args: None)
    tool = Tool()
    load_tool = agent_with_tools.Agent._load_tool_obj

    def load_registered_tool(agent: agent_with_tools.Agent, config: dict[str, Any]) -> object:
        return tool if config["component_name"] == "Fixture" else load_tool(agent, config)

    monkeypatch.setattr(agent_with_tools.Agent, "_load_tool_obj", load_registered_tool)
    wire: list[dict[str, Any]] = []
    answers: list[str] = []

    def response(body: dict[str, Any]) -> dict[str, Any]:
        wire.append(body)
        needs_tool = bool(body.get("tools")) and not any(message["role"] == "tool" for message in body["messages"])
        message: dict[str, Any] = {"role": "assistant", "content": "" if needs_tool else "answer"}
        if not needs_tool and answers:
            message["content"] = answers.pop(0)
        if needs_tool:
            name = body["tools"][0]["function"]["name"]
            args = {"user_prompt": "Delegate this task", "reasoning": "summarize", "context": "additional context"} if name == "Agent_0" else {"value": "called"}
            message["tool_calls"] = [{"id": "controlled-tool", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]
        return {
            "id": "controlled",
            "object": "chat.completion",
            "created": 1,
            "model": "routing-fixture",
            "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if needs_tool else "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    async def completion(**kwargs: Any) -> Any:
        return litellm.ModelResponse(**response(kwargs))

    def sdk(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "fixture.invalid"
        return httpx.Response(200, json=response(json.loads(request.content)), request=request)

    monkeypatch.setattr(litellm, "acompletion", completion)
    intercept_chat(monkeypatch, sdk)
    canvases: list[Canvas] = []
    try:
        yield {"engine": engine, "owner": owner, "id": identifier, "provider": provider_id, "instance": instance_id, "wire": wire, "answers": answers, "tool": tool, "canvases": canvases}
    finally:
        for canvas in canvases:
            for node in canvas.components.values():
                if isinstance(component := node["obj"], llm.LLM) and component.chat_mdl is not None:
                    await component.chat_mdl.aclose()
            canvas._thread_pool.shutdown(wait=True)
        with Session(engine) as writer:
            writer.execute(delete(TenantModel).where(TenantModel.id == identifier))
            writer.execute(delete(TenantModelInstance).where(TenantModelInstance.id == instance_id))
            writer.execute(delete(TenantModelProvider).where(TenantModelProvider.id == provider_id))
            writer.commit()
        with Session(engine) as reader:
            absent = [reader.get(model, key) is None for model, key in [(TenantModel, identifier), (TenantModelInstance, instance_id), (TenantModelProvider, provider_id)]]
            assert all(absent)
            journal.event("sql-cleanup-independent-readback", absent=absent, database=engine.url.database)


def load(env: dict[str, Any], kind: str, owner: str | None = None, saved: dict[str, Any] | None = None) -> tuple[Canvas, llm.LLM]:
    params: dict[str, Any] = {
        "llm_id": str(env["id"]),
        "sys_prompt": "system",
        "prompts": [{"role": "user", "content": "{sys.query}"}],
        "visual_files_var": "sys.visual_files",
        "cite": False,
        "max_retries": 0,
    }
    if saved is not None:
        params = saved
    elif kind == "Agent":
        params.update(tools=[{"component_name": "Fixture", "params": {}}], max_rounds=2)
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
        tenant_id=owner or env["owner"],
    )
    env["canvases"].append(canvas)
    return canvas, canvas.get_component_obj("node")


@pytest.mark.parametrize("kind", ["LLM", "Agent"])
async def test_registered_chat_and_cv_invocation_restores_text_and_reuses_tools(routing: dict[str, Any], kind: str) -> None:
    env = routing
    canvas, component = load(env, kind)
    initial = component.chat_mdl
    assert isinstance(initial.mdl, LiteLLMBase)
    canvas.globals["sys.visual_files"] = [IMAGE]
    [event async for event in canvas.run(query="image")]
    assert not canvas.error and component.output("content") == "answer"
    vision = component.chat_mdl
    assert isinstance(vision.mdl, CvModel["OpenAI"]) and vision.db is None
    assert initial._provider_closed
    first_request = env["wire"][0]
    assert IMAGE in json.dumps(first_request["messages"])
    if kind == "Agent":
        assert vision.mdl.max_rounds == vision.mdl._tool_chat_model.max_rounds == 2
        assert vision.verbose_tool_use is False and env["tool"].calls == ["called"]
    canvas.globals["sys.visual_files"] = []
    [event async for event in canvas.run(query="text")]
    assert not canvas.error and component.output("content") == "answer"
    assert isinstance(component.chat_mdl.mdl, LiteLLMBase) and component.chat_mdl.db is None
    assert vision._provider_closed and vision.mdl.client.is_closed() and vision.mdl.async_client.is_closed()
    text = component.chat_mdl
    [event async for event in canvas.run(query="same type")]
    assert not canvas.error and component.chat_mdl is text
    with Session(env["engine"]) as reader:
        assert reader.get(TenantModel, env["id"]).used_tokens > 0
        assert reader.get(TenantModel, env["id"]).model_types == ["chat", "image2text"]
    if kind == "Agent":
        assert env["tool"].calls == ["called"] * 3
    with Session(env["engine"]) as writer:
        writer.get(TenantModelInstance, env["instance"]).api_key = "fixture-rotated"
        model = writer.get(TenantModel, env["id"])
        model.extra = {**model.extra, "is_tools": False}
        writer.commit()
    [event async for event in canvas.run(query="configuration changed")]
    assert not canvas.error and component.chat_mdl is not text and text._provider_closed
    assert env["wire"][-1]["api_key"] == "fixture-rotated"
    assert not env["wire"][-1].get("tools")
    if kind == "Agent":
        assert env["tool"].calls == ["called"] * 3


@pytest.mark.parametrize("kind", ["LLM", "Agent"])
async def test_registered_vision_failure_is_private_and_next_text_turn_recovers(routing: dict[str, Any], kind: str) -> None:
    canvas, component = load(routing, kind)
    marker = "synthetic-vision-diagnostic"
    routing["answers"].append(f"**ERROR**: {marker}")
    canvas.globals["sys.visual_files"] = [IMAGE]
    failed = [event async for event in canvas.run(query="image")]
    assert marker in canvas.error and component.error() == canvas.error
    assert marker not in str(canvas) and marker not in json.dumps(failed)
    assert not any(event["event"] in {"workflow_finished", "message_end"} for event in failed)
    errors = [event["data"] for event in failed if event["event"] == "node_finished" and event["data"]["error"]]
    assert len(errors) == 1 and errors[0]["component_id"] == "node"
    assert errors[0]["error"] == errors[0]["outputs"]["_ERROR"] == canvas.public_error == "Model execution failed."
    vision = component.chat_mdl
    assert vision is not None and isinstance(vision.mdl, CvModel["OpenAI"])
    assert IMAGE in json.dumps(routing["wire"][0]["messages"])
    calls = ["called"] if kind == "Agent" else []
    assert routing["tool"].calls == calls
    assert len(routing["wire"]) == 1 + len(calls)

    canvas.globals["sys.visual_files"] = []
    resumed = [event async for event in canvas.run(query="text")]
    assert vision._provider_closed and component.chat_mdl is not None and isinstance(component.chat_mdl.mdl, LiteLLMBase)
    assert not canvas.error and not canvas.public_error and component.error() is None
    assert resumed[-1]["event"] == "workflow_finished" and resumed[-1]["data"]["outputs"]["content"] == "answer"
    assert marker not in str(canvas) and marker not in json.dumps(resumed)
    assert all(marker not in json.dumps(body["messages"]) for body in routing["wire"])
    assert routing["tool"].calls == calls * 2
    assert len(routing["wire"]) == 2 * (1 + len(calls))


@pytest.mark.parametrize("kind", ["LLM", "Agent"])
@pytest.mark.parametrize("denial", ["foreign", "inactive-model", "inactive-instance", "inactive-provider", "unsupported"])
async def test_registered_denials_make_zero_provider_and_tool_calls(routing: dict[str, Any], kind: str, denial: str) -> None:
    env = routing
    canvas, component = load(env, kind)
    if denial == "foreign":
        canvas._tenant_id = uuid4().hex
    else:
        with Session(env["engine"]) as writer:
            if denial == "inactive-model":
                writer.get(TenantModel, env["id"]).status = "inactive"
            elif denial == "inactive-instance":
                writer.get(TenantModelInstance, env["instance"]).status = "inactive"
            elif denial == "inactive-provider":
                writer.get(TenantModelProvider, env["provider"]).status = "inactive"
            else:
                writer.get(TenantModel, env["id"]).model_type = MODEL_TYPE_BITS["embedding"]
            writer.commit()
    canvas.globals["sys.visual_files"] = [IMAGE]
    [event async for event in canvas.run(query="rejected")]
    assert canvas.error and env["wire"] == [] and env["tool"].calls == []
    with Session(env["engine"]) as reader:
        assert reader.scalar(select(TenantModel.used_tokens).where(TenantModel.id == env["id"])) == 0


async def test_agent_instance_alias_revalidates_before_each_turn(routing: dict[str, Any]) -> None:
    env = routing
    canvas, component = load({**env, "id": env["instance"]}, "Agent")
    canvas.globals["sys.visual_files"] = []
    [event async for event in canvas.run(query="first")]
    assert not canvas.error and component.output("content") == "answer"
    assert component._param.llm_id == env["instance"]
    assert env["tool"].calls == ["called"]
    previous = len(env["wire"])
    with Session(env["engine"]) as writer:
        other = TenantModel(id=uuid4().hex, provider_id=env["provider"], instance_id=env["instance"], model_name="second", model_type=MODEL_TYPE_BITS["chat"])
        second = other.id
        writer.add(other)
        writer.commit()
    try:
        [event async for event in canvas.run(query="ambiguous")]
        assert canvas.error and len(env["wire"]) == previous and env["tool"].calls == ["called"]
        with Session(env["engine"]) as reader:
            assert reader.get(TenantModel, second).used_tokens == 0
            assert reader.get(TenantModel, env["id"]).used_tokens > 0
        with Session(env["engine"]) as writer:
            writer.get(TenantModel, second).status = "inactive"
            writer.commit()
        [event async for event in canvas.run(query="unique")]
        assert not canvas.error and len(env["wire"]) > previous and env["tool"].calls == ["called", "called"]
    finally:
        with Session(env["engine"]) as writer:
            writer.execute(delete(TenantModel).where(TenantModel.id == second))
            writer.commit()
        with Session(env["engine"]) as reader:
            assert reader.get(TenantModel, second) is None


@pytest.mark.parametrize("denial", ["foreign", "inactive-instance", "inactive-provider", "inactive-model", "non-chat", "llm"])
async def test_agent_instance_denials_have_no_provider_effect(routing: dict[str, Any], denial: str) -> None:
    env = routing
    with Session(env["engine"]) as writer:
        if denial == "inactive-instance":
            writer.get(TenantModelInstance, env["instance"]).status = "inactive"
        elif denial == "inactive-provider":
            writer.get(TenantModelProvider, env["provider"]).status = "inactive"
        elif denial == "inactive-model":
            writer.get(TenantModel, env["id"]).status = "inactive"
        elif denial == "non-chat":
            writer.get(TenantModel, env["id"]).model_type = MODEL_TYPE_BITS["image2text"]
        writer.commit()
    canvas, _ = load({**env, "id": env["instance"]}, "LLM" if denial == "llm" else "Agent", owner=uuid4().hex if denial == "foreign" else None)
    canvas.globals["sys.visual_files"] = []
    [event async for event in canvas.run(query="refused")]
    assert canvas.error and not env["wire"] and not env["tool"].calls
    with Session(env["engine"]) as reader:
        assert reader.get(TenantModel, env["id"]).used_tokens == 0


async def test_nested_agent_resolves_the_child_instance_in_the_parent_tenant(routing: dict[str, Any]) -> None:
    """Exercise the editor's AgentBottom -> AgentTop edge through the actual tool router."""
    env = routing
    saved = json.loads((Path(__file__).parents[1] / "fixtures" / "agent_nested_tool.json").read_text())
    saved["llm_id"] = env["id"]
    saved["tools"][0]["params"]["llm_id"] = env["instance"]
    canvas, parent = load(env, "Agent", saved=saved)
    assert isinstance(parent, agent_with_tools.Agent)
    child = parent.tools["Agent_0"]
    assert isinstance(child, agent_with_tools.Agent)
    try:
        events = [event async for event in canvas.run(query="Parent request")]
        assert not canvas.error and parent.output("content") == "answer"
        assert child._param.llm_id == env["instance"] and child.output("content") == "answer"
        assert len(env["wire"]) == 3 and env["wire"][0]["tools"][0]["function"]["name"] == "Agent_0"
        child_request = env["wire"][1]
        assert not child_request.get("tools") and child_request["temperature"] == 0
        text = json.dumps(child_request["messages"])
        assert "Work on a single request." in text and "Delegate this task" in text and "additional context" in text
        assert any(message["role"] == "tool" and "answer" in message["content"] for message in env["wire"][2]["messages"])
        assert "fixture-key" not in json.dumps(events, default=str) and "fixture.invalid" not in json.dumps(events, default=str)
        with Session(env["engine"]) as db:
            db.get(TenantModelInstance, env["instance"]).status = "inactive"
            db.commit()
        prior = len(env["wire"])
        outcome = await parent.toolcall_session.tool_call_async("Agent_0", {"user_prompt": "reject", "context": "private", "reasoning": "test"})
        assert len(env["wire"]) == prior and "fixture.invalid" not in str(outcome) and env["instance"] not in str(outcome)
    finally:
        if child.chat_mdl is not None:
            await child.chat_mdl.aclose()


@pytest.mark.parametrize("reference", ["id", "instance"])
async def test_categorize_revalidates_registered_model_and_routes(routing: dict[str, Any], reference: str) -> None:
    env = routing
    params = {
        "llm_id": str(env[reference]),
        "query": "sys.query",
        "max_retries": 0,
        "message_history_window_size": 0,
        "category_description": {"Greeting": {"description": "friendly", "examples": ["hello"], "to": ["welcome"]}, "Other": {"to": ["other"]}},
    }
    graph = {
        "components": {
            "begin": {"obj": {"component_name": "Begin", "params": {"prologue": ""}}, "upstream": [], "downstream": ["category"]},
            "category": {"obj": {"component_name": "Categorize", "params": params}, "upstream": ["begin"], "downstream": ["welcome", "other"]},
            "welcome": {"obj": {"component_name": "Message", "params": {"content": ["Selected {category@category_name}"]}}, "upstream": ["category"], "downstream": []},
            "other": {"obj": {"component_name": "Message", "params": {"content": ["Not selected"]}}, "upstream": ["category"], "downstream": []},
        },
        "path": [],
        "history": [],
        "retrieval": [],
    }
    canvas = Canvas(json.dumps(graph), tenant_id=env["owner"])
    env["canvases"].append(canvas)
    component = canvas.get_component_obj("category")
    bundle = component.chat_mdl
    env["answers"].append("Greeting")
    events = [event async for event in canvas.run(query="hi")]
    assert not canvas.error and component.chat_mdl is bundle
    assert component.output("category_name") == "Greeting"
    assert "".join(event["data"]["content"] for event in events if event["event"] == "message") == "Selected Greeting"
    assert len(env["wire"]) == 1
    request = env["wire"][0]
    assert any('USER: "hello" -> Greeting' in message["content"] for message in request["messages"] if message["role"] == "system")
    assert 'USER: "hi"' in request["messages"][-1]["content"]
    with Session(env["engine"]) as reader:
        used = reader.get(TenantModel, env["id"]).used_tokens
        assert used > 0
    with Session(env["engine"]) as writer:
        writer.get(TenantModel, env["id"]).status = "inactive"
        writer.commit()
    events = [event async for event in canvas.run(query="denied")]
    assert canvas.error and len(env["wire"]) == 1 and not any(event["event"] == "message" for event in events)
    with Session(env["engine"]) as writer:
        row = writer.get(TenantModel, env["id"])
        assert row.used_tokens == used
        row.status = "active"
        row.extra = {**row.extra, "max_tokens": row.max_tokens + 1}
        writer.commit()
    env["answers"].append("Other")
    events = [event async for event in canvas.run(query="next")]
    assert not canvas.error and len(env["wire"]) == 2
    assert component.chat_mdl is not bundle and bundle._provider_closed
    assert "".join(event["data"]["content"] for event in events if event["event"] == "message") == "Not selected"
    assert not env["tool"].calls


@pytest.mark.parametrize("denial", ["foreign", "inactive-instance", "non-chat"])
async def test_categorize_refuses_unavailable_model(routing: dict[str, Any], denial: str) -> None:
    env = routing
    with Session(env["engine"]) as writer:
        if denial == "inactive-instance":
            writer.get(TenantModelInstance, env["instance"]).status = "inactive"
        if denial == "non-chat":
            writer.get(TenantModel, env["id"]).model_type = MODEL_TYPE_BITS["image2text"]
        writer.commit()
    params = {"llm_id": str(env["id"]), "category_description": {"Selected": {"to": ["never"]}}}
    canvas, component = load(env, "Categorize", saved=params, owner=uuid4().hex if denial == "foreign" else None)
    [event async for event in canvas.run(query="refused")]
    assert canvas.error and not env["wire"] and not env["tool"].calls
    assert not component.output("category_name")
    with Session(env["engine"]) as reader:
        assert reader.get(TenantModel, env["id"]).used_tokens == 0


async def test_llm_reference_reloads_rotated_instance_without_crossing_names(routing: dict[str, Any]) -> None:
    env = routing
    canvas, component = load(env, "LLM")
    canvas.globals["sys.visual_files"] = []
    with Session(env["engine"]) as writer:
        registered = register_model(
            writer,
            tenant_id=env["owner"],
            provider_name="OpenAI",
            model_name="routing-fixture",
            model_types=("chat",),
            instance_name="other",
            api_key="other-fixture",
            base_url="http://other.invalid/v1",
        )
        other_id, other_instance = registered.id, registered.instance_id
        writer.commit()
    try:
        original = component.chat_mdl
        for key, host in [("fixture", "fixture"), ("rotated-fixture", "replacement")]:
            if host == "replacement":
                with Session(env["engine"]) as writer:
                    row = writer.get(TenantModelInstance, env["instance"])
                    row.base_url = f"http://{host}.invalid/v1"
                    row.api_key = key
                    writer.commit()
            [event async for event in canvas.run(query="invoke selected model")]
            assert not canvas.error and component.output("content") == "answer"
            body = env["wire"][-1]
            assert body["model"].split("/")[-1] == "routing-fixture" and body["api_base"] == f"http://{host}.invalid/v1"
            assert body["api_key"] == key
        assert len(env["wire"]) == 2 and original._provider_closed and component.chat_mdl is not original
        with Session(env["engine"]) as reader:
            assert reader.get(TenantModel, other_id).used_tokens == 0
            assert reader.get(TenantModel, env["id"]).used_tokens > 0
    finally:
        with Session(env["engine"]) as writer:
            writer.execute(delete(TenantModel).where(TenantModel.id == other_id))
            writer.execute(delete(TenantModelInstance).where(TenantModelInstance.id == other_instance))
            writer.commit()
        with Session(env["engine"]) as reader:
            assert reader.get(TenantModel, other_id) is None and reader.get(TenantModelInstance, other_instance) is None
