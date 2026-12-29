"""Research turns and native claims must not borrow a bound provider or its transport."""

import asyncio
import json
import threading
from functools import partial
from typing import Any

import pytest
from sqlalchemy.orm import Session

from api.db.services import tenant_llm_service
from api.db.services.llm_service import LLMBundle, llm_bundle_scope
from api.db.services.tenant_llm_service import PreparedTenantLLM, TenantLLMService
from core.advanced_rag import RAGTools, agentic_rag_graph
from core.advanced_rag.harness.agent import research_agent_loop
from core.advanced_rag.harness.types import ClaimTarget, Row


class Provider:
    def __init__(self, config: Row, lang: str, **options: Any) -> None:
        self.lock = threading.Lock()
        self.closed = 0
        self.config = config
        self.lang = lang
        self.is_tools = False
        self.session: Any = None
        self.max_retries = options.get("max_retries", 5)
        self.base_delay = options.get("retry_interval", 0.4)
        self.max_rounds = options.get("max_rounds", 4)

    def bind_tools(self, session: Any, tools: list[Any]) -> None:
        self.is_tools = bool(tools)
        self.session = session

    async def async_chat_with_tools(self, system: str, history: list[Row], params: Row) -> tuple[str, int]:
        claim = json.loads(history[0]["content"])["claim"]
        await asyncio.sleep(0)
        assert self.session._claim == claim
        if claim == "failed":
            raise ValueError("provider failure")
        if claim == "cancelled":
            raise asyncio.CancelledError
        return "complete", 0

    async def aclose(self) -> None:
        self.closed += 1


def model_config() -> Row:
    return {
        "mdl_type": "chat",
        "llm_factory": "Fixture",
        "llm_name": "research",
        "is_tools": True,
        "max_tokens": 4096,
        "api_key": "local-only",
        "parameters": {"modes": ["test"]},
    }


@pytest.fixture
def providers(monkeypatch: pytest.MonkeyPatch) -> list[Provider]:
    instances: list[Provider] = []

    def create(config: Row, lang: str, **options: Any) -> Provider:
        assert "trace_context" not in options and "langfuse_user_id" not in options and "resolved_config" not in options
        instance = Provider(config, lang, **options)
        instances.append(instance)
        return instance

    monkeypatch.setattr(TenantLLMService, "model_instance_from_config", staticmethod(create))
    monkeypatch.setattr(tenant_llm_service.TenantLangfuseService, "filter_by_tenant", staticmethod(lambda *_args, **_kwargs: None))
    return instances


@pytest.mark.parametrize("prepared", [False, True])
async def test_clones_use_the_same_resolution_but_private_clients_and_tool_state(providers: list[Provider], prepared: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    config = model_config()
    options: Row = {
        "trace_context": {"trace_id": "one"},
        "langfuse_session_id": "session",
        "langfuse_trace_tenant_id": "reader",
        "langfuse_user_id": "user",
        "verbose_tool_use": True,
        "max_rounds": 9,
        "max_retries": 0,
        "retry_interval": 0.1,
    }
    async with llm_bundle_scope():
        if prepared:
            original = LLMBundle.from_prepared(PreparedTenantLLM("owner", config, None), lang="English", **options)
        else:
            monkeypatch.setattr(TenantLLMService, "resolve_model_instance_config", staticmethod(lambda *_args: {**config, "api_key": "selected"}))
            with Session() as db:
                original = LLMBundle(db, "owner", config, lang="English", **options)
        original.bind_tools("application", ["existing"])
        monkeypatch.setattr(TenantLLMService, "resolve_model_instance_config", staticmethod(lambda *_args: pytest.fail("repeated database resolution")))
        private = original.clone()
        assert private.db is None and private.tenant_id == "owner"
        assert private.lang == private.mdl.lang == "English"
        assert private.mdl.config["api_key"] == ("local-only" if prepared else "selected")
        assert not private.mdl.is_tools and private.mdl.session is None
        assert private.mdl.lock is not original.mdl.lock
        assert private.max_length == 4096 and private.verbose_tool_use
        assert private.langfuse_session_id == "session" and private.langfuse_user_id == "user" and private.langfuse_trace_tenant_id == "reader"
        assert private.trace_context == original.trace_context
        private.trace_context["trace_id"] = "different"
        private.model_config["parameters"]["modes"].append("private")
        private.bind_tools("research", ["lookup"])
        assert (private.mdl.max_retries, private.mdl.base_delay, private.mdl.max_rounds) == (0, 0.1, 9)
        assert original.mdl.session == "application" and original.trace_context == {"trace_id": "one"}
        assert original.model_config["parameters"]["modes"] == ["test"]
    assert [model.closed for model in providers] == [1, 1]
    with pytest.raises(RuntimeError, match="closed"):
        original.clone()


async def test_native_claims_have_private_bindings_and_close_on_abort(providers: list[Provider], monkeypatch: pytest.MonkeyPatch) -> None:
    original = LLMBundle.from_prepared(PreparedTenantLLM("owner", model_config(), None), max_rounds=35)
    original.bind_tools("application", ["existing"])

    async def lookup(**kwargs: Any) -> Row:
        return {"chunks": [], "doc_aggs": [], "total": 0}

    async def run(tools: RAGTools, question: str, query: str) -> None:
        assert tools.chat_mdl is not original and tools.chat_mdl.mdl.session is None
        assert tools.within_documents("kb", ["doc"]).chat_mdl is tools.chat_mdl
        results = await asyncio.gather(*(research_agent_loop(tools, ClaimTarget(name, name), "") for name in ("first", "second", "failed", "cancelled")), return_exceptions=True)
        assert all(isinstance(value, dict) for value in results[:2])
        assert isinstance(results[2], ValueError) and isinstance(results[3], asyncio.CancelledError)
        assert len(providers) == 6
        assert all(model.closed == 1 and model.max_rounds == tools.mode.max_agent_cycles - 1 for model in providers[2:])
        assert tools.chat_mdl.mdl.session is None and tools.chat_mdl.mdl.closed == 0

    monkeypatch.setattr(agentic_rag_graph, "run_agentic_rag", run)
    turn = RAGTools(original, {}, partial(lookup, tenant_id=["owner"], kb_names=["library"], kb_ids=["kb"]))
    await turn.research(await lookup(), "question", "query")
    assert turn.chat_mdl is original and original.mdl.session == "application" and original.mdl.max_rounds == 35
    assert providers[1].closed == 1 and original.mdl.closed == 0
    await original.aclose()
    assert all(model.closed == 1 for model in providers)


async def test_cancel_during_construction_drains_and_closes_the_new_provider(providers: list[Provider], monkeypatch: pytest.MonkeyPatch) -> None:
    original = LLMBundle.from_prepared(PreparedTenantLLM("owner", {**model_config(), "is_tools": False}, None))
    registered, release = threading.Event(), threading.Event()
    create = TenantLLMService.model_instance_from_config

    def slow(config: Row, lang: str, **options: Any) -> Provider:
        registered.set()
        assert release.wait(timeout=5)
        return create(config, lang=lang, **options)

    async def open_clone() -> None:
        async with original.isolated():
            pytest.fail("a cancelled clone must never be handed to research")

    monkeypatch.setattr(TenantLLMService, "model_instance_from_config", staticmethod(slow))
    task = asyncio.create_task(open_clone())
    try:
        assert await asyncio.to_thread(registered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [instance.closed for instance in providers] == [0, 1]
    await original.aclose()
