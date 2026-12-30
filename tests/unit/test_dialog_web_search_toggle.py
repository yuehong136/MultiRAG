"""Request-level web-search opt-in behavior for dialog retrieval pipelines."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from functools import partial
from types import SimpleNamespace
from typing import Any, NoReturn

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

import core.advanced_rag.agentic_rag as deep_research_module
from api.db.db_models import Dialog
from api.db.services import dialog_service
from api.db.services.llm_service import LLMBundle


class _GenerationReached(RuntimeError):
    """Stop a fully stubbed chat pipeline once answer generation is reached."""


class _ReasonerConstructed(RuntimeError):
    """Stop a chat pipeline after recording the RAGTools contract."""


class _DeepResearchBundle(LLMBundle):
    """Nominal LLMBundle instance required by the core package's beartype hook."""

    def __init__(self) -> None:
        self.db = None


class _PipelineBundle(LLMBundle):
    """Chat-model probe shared by the synchronous and asynchronous pipelines."""

    def __init__(self) -> None:
        self.db = None
        self.max_length = 1024

    def clone(self) -> _PipelineBundle:
        return _PipelineBundle()

    def chat(
        self,
        system: str,
        history: list[dict[str, Any]],
        gen_conf: dict[str, Any],
        **kwargs: Any,
    ) -> str:
        raise _GenerationReached

    async def async_chat(
        self,
        system: str,
        history: list[dict[str, Any]],
        gen_conf: dict[str, Any],
        **kwargs: Any,
    ) -> str:
        raise _GenerationReached


@dataclass
class _PipelineProbe:
    dialog: Dialog
    messages: list[dict[str, str]]
    tavily_calls: list[tuple[str, str]]


@pytest.fixture
def dialog_pipeline_stubs(monkeypatch: pytest.MonkeyPatch) -> _PipelineProbe:
    """Keep both chat pipelines offline while leaving their web gates observable."""
    bundle = _PipelineBundle()
    kb = SimpleNamespace(id="kb-1", name="dataset", tenant_id="tenant-unit", parser_config={})
    tavily_calls: list[tuple[str, str]] = []

    def fake_llm_type(_db: Session, _tenant_id: str, _llm_id: str) -> list[str]:
        return ["chat"]

    def fake_primary_model_config(_db: Session, _dialog: Any) -> dict[str, Any]:
        return {"llm_name": "chat-model", "mdl_type": "chat", "max_tokens": 8192}

    def fake_langfuse_keys(
        cls: type[Any],
        _db: Session,
        tenant_id: str,
    ) -> None:
        return None

    def fake_get_models(
        _db: Session,
        _dialog: Any,
    ) -> tuple[list[SimpleNamespace], None, None, _PipelineBundle, None]:
        return ([kb] if _dialog.kb_ids else []), None, None, bundle, None

    def fake_field_map(
        cls: type[Any],
        _db: Session,
        _kb_ids: list[str],
    ) -> dict[str, Any]:
        return {}

    async def fake_retrieval(*args: Any, **kwargs: Any) -> dict[str, list[Any]]:
        return {"chunks": [], "doc_aggs": []}

    def fake_message_fit_in(
        messages: list[dict[str, Any]],
        _max_length: int,
    ) -> tuple[int, list[dict[str, Any]]]:
        return 1, messages

    def fake_kb_prompt(
        _kbinfos: dict[str, Any],
        _max_tokens: int,
    ) -> list[str]:
        return []

    class TavilySpy:
        def __init__(self, api_key: str) -> None:
            self.api_key = api_key

        def retrieve_chunks(self, question: str) -> dict[str, list[Any]]:
            tavily_calls.append((self.api_key, question))
            return {"chunks": [], "doc_aggs": []}

    monkeypatch.setattr(
        dialog_service,
        "resolve_model_type",
        fake_llm_type,
    )
    monkeypatch.setattr(
        dialog_service,
        "_resolve_dialog_primary_model_config",
        fake_primary_model_config,
    )
    monkeypatch.setattr(
        dialog_service.TenantLangfuseService,
        "filter_by_tenant",
        classmethod(fake_langfuse_keys),
    )
    monkeypatch.setattr(dialog_service, "get_models", fake_get_models)
    monkeypatch.setattr(dialog_service, "_research_sources", lambda _db, dialog, _depth: {key: (dialog.tenant_id, []) for key in dialog.kb_ids})
    monkeypatch.setattr(
        dialog_service.KnowledgebaseService,
        "get_field_map",
        classmethod(fake_field_map),
    )
    monkeypatch.setattr(
        dialog_service.settings,
        "retriever",
        SimpleNamespace(retrieval=fake_retrieval, retrieval_by_children=lambda chunks, *_: chunks),
    )
    monkeypatch.setattr(dialog_service, "message_fit_in", fake_message_fit_in)
    monkeypatch.setattr(dialog_service, "kb_prompt", fake_kb_prompt)
    monkeypatch.setattr(dialog_service, "Tavily", TavilySpy)

    dialog = Dialog(
        kb_ids=["kb-1"],
        llm_id="chat-model",
        tenant_id="tenant-unit",
        llm_setting={},
        prompt_config={
            "system": "Use {knowledge}",
            "parameters": [{"key": "knowledge", "optional": False}],
            "tavily_api_key": "tavily-key",
        },
        meta_data_filter=None,
        top_n=6,
        similarity_threshold=0.2,
        vector_similarity_weight=0.3,
        search_mode=None,
    )
    return _PipelineProbe(
        dialog=dialog,
        messages=[{"role": "user", "content": "question"}],
        tavily_calls=tavily_calls,
    )


def _patch_web_search_decision(
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
) -> list[tuple[dict[str, Any], object]]:
    calls: list[tuple[dict[str, Any], object]] = []

    def decide(prompt_config: dict[str, Any], internet: object = None) -> bool:
        calls.append((prompt_config, internet))
        return enabled

    monkeypatch.setattr(dialog_service, "_should_use_web_search", decide)
    return calls


@pytest.mark.parametrize(
    ("internet", "expected"),
    [
        pytest.param(None, False, id="none"),
        pytest.param(False, False, id="bool-false"),
        pytest.param(0, False, id="int-zero"),
        pytest.param(0.0, False, id="float-zero"),
        pytest.param("", False, id="empty-string"),
        pytest.param(" false ", False, id="string-false"),
        pytest.param("no", False, id="string-no"),
        pytest.param("OFF", False, id="string-off"),
        pytest.param("unknown", False, id="unknown-string"),
        pytest.param(2, False, id="other-number"),
        pytest.param(True, True, id="bool-true"),
        pytest.param(1, True, id="int-one"),
        pytest.param(1.0, True, id="float-one"),
        pytest.param(" true ", True, id="string-true"),
        pytest.param("1", True, id="string-one"),
        pytest.param("YES", True, id="string-yes"),
        pytest.param("on", True, id="string-on"),
    ],
)
def test_should_use_web_search_requires_explicit_opt_in(
    internet: object,
    expected: bool,
) -> None:
    assert (
        dialog_service._should_use_web_search(
            {"tavily_api_key": "tavily-key"},
            internet,
        )
        is expected
    )


def test_should_use_web_search_defaults_off_and_requires_key() -> None:
    assert dialog_service._should_use_web_search({"tavily_api_key": "tavily-key"}) is False
    assert dialog_service._should_use_web_search({}, True) is False
    assert dialog_service._should_use_web_search({"tavily_api_key": ""}, True) is False


@pytest.mark.parametrize(
    ("internet_enabled", "api_key", "expected_calls"),
    [
        pytest.param(False, "tavily-key", 0, id="disabled-with-key"),
        pytest.param(True, "tavily-key", 1, id="enabled-with-key"),
        pytest.param(True, "", 0, id="enabled-without-key"),
    ],
)
async def test_deep_researcher_web_retrieval_requires_capability(
    monkeypatch: pytest.MonkeyPatch,
    internet_enabled: bool,
    api_key: str,
    expected_calls: int,
) -> None:
    tavily_calls: list[tuple[str, str]] = []

    class TavilySpy:
        def __init__(self, key: str) -> None:
            self.api_key = key

        def retrieve_chunks(self, question: str) -> dict[str, list[dict[str, str]]]:
            tavily_calls.append((self.api_key, question))
            return {
                "chunks": [{"chunk_id": "web-chunk"}],
                "doc_aggs": [{"doc_id": "web-doc"}],
            }

    async def retrieve_from_kb(
        *,
        question: str,
        must_not: dict[str, str],
    ) -> dict[str, list[dict[str, str]]]:
        assert question == "search query"
        assert must_not == {"exists": "compile_kwd"}
        return {
            "chunks": [{"chunk_id": "kb-chunk"}],
            "doc_aggs": [{"doc_id": "kb-doc"}],
        }

    monkeypatch.setattr(deep_research_module, "Tavily", TavilySpy)
    reasoner = deep_research_module.RAGTools(
        _DeepResearchBundle(),
        {"tavily_api_key": api_key},
        partial(retrieve_from_kb),
        internet_enabled=internet_enabled,
    )

    result = await reasoner._retrieve_information("search query")

    assert len(tavily_calls) == expected_calls
    assert result["total"] == 0
    expected_chunk_ids = ["kb-chunk"]
    expected_doc_ids = ["kb-doc"]
    if expected_calls:
        expected_chunk_ids.append("web-chunk")
        expected_doc_ids.append("web-doc")
    assert [chunk["chunk_id"] for chunk in result["chunks"]] == expected_chunk_ids
    assert [doc["doc_id"] for doc in result["doc_aggs"]] == expected_doc_ids


async def test_deep_researcher_defaults_web_retrieval_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tavily_calls: list[str] = []

    class TavilySpy:
        def __init__(self, _api_key: str) -> None:
            pass

        def retrieve_chunks(self, question: str) -> dict[str, list[Any]]:
            tavily_calls.append(question)
            return {"chunks": [], "doc_aggs": []}

    monkeypatch.setattr(deep_research_module, "Tavily", TavilySpy)
    reasoner = deep_research_module.RAGTools(
        _DeepResearchBundle(),
        {"tavily_api_key": "tavily-key"},
    )

    await reasoner._retrieve_information("search query")

    assert tavily_calls == []


async def test_deep_researcher_accumulates_retrieval_totals() -> None:
    reasoner = deep_research_module.RAGTools(
        _DeepResearchBundle(),
        {},
    )
    chunk_info = {
        "total": 2,
        "chunks": [{"chunk_id": "existing"}],
        "doc_aggs": [{"doc_id": "existing-doc"}],
    }
    new_info = {
        "total": 3,
        "chunks": [{"chunk_id": "new"}],
        "doc_aggs": [{"doc_id": "new-doc"}],
    }

    reasoner.merge(chunk_info, new_info)

    assert chunk_info["total"] == 5
    assert [chunk["chunk_id"] for chunk in chunk_info["chunks"]] == ["existing", "new"]
    assert [doc["doc_id"] for doc in chunk_info["doc_aggs"]] == ["existing-doc", "new-doc"]


async def test_deep_researcher_always_emits_end_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reasoner = deep_research_module.RAGTools(
        _DeepResearchBundle(),
        {},
    )
    events: list[str] = []

    async def fail_research(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("research failed")

    async def record_event(message: str) -> None:
        events.append(message)

    monkeypatch.setattr(reasoner, "_research", fail_research)

    with pytest.raises(RuntimeError, match="research failed"):
        await reasoner.research(
            {"total": 0, "chunks": [], "doc_aggs": []},
            "question",
            "query",
            callback=record_event,
        )

    assert events == ["<START_DEEP_RESEARCH>", "<END_DEEP_RESEARCH>"]


async def test_deep_research_event_bridge_emits_one_ordered_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reasoner = deep_research_module.RAGTools(
        _DeepResearchBundle(),
        {},
    )

    async def fake_research(
        chunk_info: dict[str, Any],
        question: str,
        query: str,
        depth: int = 3,
        callback: Any = None,
    ) -> None:
        assert question == query == "question"
        assert callback is not None
        await callback("<START_DEEP_RESEARCH>")
        await callback("searching")
        await callback("<END_DEEP_RESEARCH>")

    monkeypatch.setattr(reasoner, "research", fake_research)

    events = [
        event
        async for event in dialog_service._deep_research_events(
            reasoner,
            {"total": 0, "chunks": [], "doc_aggs": []},
            "question",
        )
    ]

    assert events == [
        "<START_DEEP_RESEARCH><br/>",
        "searching<br/>",
        "<END_DEEP_RESEARCH><br/>",
    ]


async def test_deep_research_event_bridge_propagates_failure_after_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reasoner = deep_research_module.RAGTools(
        _DeepResearchBundle(),
        {},
    )
    events: list[str] = []

    async def fake_research(
        chunk_info: dict[str, Any],
        question: str,
        query: str,
        depth: int = 3,
        callback: Any = None,
    ) -> None:
        assert question == query == "question"
        assert callback is not None
        await callback("<START_DEEP_RESEARCH>")
        await callback("<END_DEEP_RESEARCH>")
        raise RuntimeError("research failed")

    monkeypatch.setattr(reasoner, "research", fake_research)

    with pytest.raises(RuntimeError, match="research failed"):
        async for event in dialog_service._deep_research_events(
            reasoner,
            {"total": 0, "chunks": [], "doc_aggs": []},
            "question",
        ):
            events.append(event)

    assert events == [
        "<START_DEEP_RESEARCH><br/>",
        "<END_DEEP_RESEARCH><br/>",
    ]


async def test_deep_research_event_bridge_cancels_on_early_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reasoner = deep_research_module.RAGTools(
        _DeepResearchBundle(),
        {},
    )
    cancelled = asyncio.Event()

    async def fake_research(
        chunk_info: dict[str, Any],
        question: str,
        query: str,
        depth: int = 3,
        callback: Any = None,
    ) -> None:
        assert question == query == "question"
        assert callback is not None
        await callback("<START_DEEP_RESEARCH>")
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(reasoner, "research", fake_research)
    events = dialog_service._deep_research_events(
        reasoner,
        {"total": 0, "chunks": [], "doc_aggs": []},
        "question",
    )

    assert await anext(events) == "<START_DEEP_RESEARCH><br/>"
    await asyncio.wait_for(events.aclose(), timeout=0.5)

    assert cancelled.is_set()


def test_sync_event_bridge_cancels_on_early_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reasoner = deep_research_module.RAGTools(
        _DeepResearchBundle(),
        {},
    )
    cancelled: list[bool] = []

    async def fake_research(
        chunk_info: dict[str, Any],
        question: str,
        query: str,
        depth: int = 3,
        callback: Any = None,
    ) -> None:
        assert question == query == "question"
        assert callback is not None
        await callback("<START_DEEP_RESEARCH>")
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    monkeypatch.setattr(reasoner, "research", fake_research)
    events = dialog_service.sync_async_generator(
        dialog_service._deep_research_events(
            reasoner,
            {"total": 0, "chunks": [], "doc_aggs": []},
            "question",
        )
    )

    assert next(events) == "<START_DEEP_RESEARCH><br/>"
    events.close()

    assert cancelled == [True]


def test_chat_without_retrieval_source_continues_to_generation(
    monkeypatch: pytest.MonkeyPatch,
    db: Session,
    dialog_pipeline_stubs: _PipelineProbe,
) -> None:
    dialog_pipeline_stubs.dialog.kb_ids = []
    dialog_pipeline_stubs.dialog.prompt_config["empty_response"] = "no knowledge"
    dialog_pipeline_stubs.dialog.prompt_config["reasoning"] = True
    gate_calls = _patch_web_search_decision(monkeypatch, False)

    def fail_reasoner(*args: Any, **kwargs: Any) -> NoReturn:
        raise AssertionError("RAGTools should not run without a retrieval source")

    monkeypatch.setattr(dialog_service, "RAGTools", fail_reasoner)

    with pytest.raises(_GenerationReached):
        list(
            dialog_service.chat(
                dialog_pipeline_stubs.dialog,
                dialog_pipeline_stubs.messages,
                db,
                stream=False,
            )
        )

    assert gate_calls == [(dialog_pipeline_stubs.dialog.prompt_config, None)]
    assert dialog_pipeline_stubs.tavily_calls == []


def test_sync_chat_reasoning_uses_shared_event_bridge(
    monkeypatch: pytest.MonkeyPatch,
    db: Session,
    dialog_pipeline_stubs: _PipelineProbe,
) -> None:
    gate_calls = _patch_web_search_decision(monkeypatch, False)

    async def fake_research(
        self: Any,
        chunk_info: dict[str, Any],
        question: str,
        query: str,
        depth: int = 3,
        callback: Any = None,
    ) -> None:
        assert question == query == "question"
        assert callback is not None
        await callback("<START_DEEP_RESEARCH>")
        await callback("<END_DEEP_RESEARCH>")

    monkeypatch.setattr(
        deep_research_module.RAGTools,
        "research",
        fake_research,
    )

    with pytest.raises(_GenerationReached):
        list(
            dialog_service.chat(
                dialog_pipeline_stubs.dialog,
                dialog_pipeline_stubs.messages,
                db,
                stream=False,
                reasoning=True,
            )
        )

    assert gate_calls == [(dialog_pipeline_stubs.dialog.prompt_config, None)]


def test_chat_separates_extracted_keywords_from_question(
    monkeypatch: pytest.MonkeyPatch,
    db: Session,
    dialog_pipeline_stubs: _PipelineProbe,
) -> None:
    dialog_pipeline_stubs.dialog.prompt_config["keyword"] = True
    _patch_web_search_decision(monkeypatch, True)

    async def fake_keyword_extraction(*_args: Any, **_kwargs: Any) -> str:
        return "alpha,beta"

    monkeypatch.setattr(dialog_service, "keyword_extraction", fake_keyword_extraction)

    with pytest.raises(_GenerationReached):
        list(
            dialog_service.chat(
                dialog_pipeline_stubs.dialog,
                dialog_pipeline_stubs.messages,
                db,
                stream=False,
            )
        )

    assert dialog_pipeline_stubs.tavily_calls == [("tavily-key", "question,alpha,beta")]


async def test_async_chat_without_retrieval_source_continues_to_generation(
    monkeypatch: pytest.MonkeyPatch,
    async_db: AsyncSession,
    dialog_pipeline_stubs: _PipelineProbe,
) -> None:
    dialog_pipeline_stubs.dialog.kb_ids = []
    dialog_pipeline_stubs.dialog.prompt_config["empty_response"] = "no knowledge"
    dialog_pipeline_stubs.dialog.prompt_config["reasoning"] = True
    gate_calls = _patch_web_search_decision(monkeypatch, False)

    def fail_reasoner(*args: Any, **kwargs: Any) -> NoReturn:
        raise AssertionError("RAGTools should not run without a retrieval source")

    monkeypatch.setattr(dialog_service, "RAGTools", fail_reasoner)

    with pytest.raises(_GenerationReached):
        async for _answer in dialog_service.async_chat(
            dialog_pipeline_stubs.dialog,
            dialog_pipeline_stubs.messages,
            async_db,
            stream=False,
        ):
            pass

    assert gate_calls == [(dialog_pipeline_stubs.dialog.prompt_config, None)]
    assert dialog_pipeline_stubs.tavily_calls == []


async def test_async_chat_separates_extracted_keywords_from_question(
    monkeypatch: pytest.MonkeyPatch,
    async_db: AsyncSession,
    dialog_pipeline_stubs: _PipelineProbe,
) -> None:
    dialog_pipeline_stubs.dialog.prompt_config["keyword"] = True
    _patch_web_search_decision(monkeypatch, True)

    async def fake_keyword_extraction(*_args: Any, **_kwargs: Any) -> str:
        return "alpha,beta"

    monkeypatch.setattr(dialog_service, "keyword_extraction", fake_keyword_extraction)

    with pytest.raises(_GenerationReached):
        async for _answer in dialog_service.async_chat(
            dialog_pipeline_stubs.dialog,
            dialog_pipeline_stubs.messages,
            async_db,
            stream=False,
        ):
            pass

    assert dialog_pipeline_stubs.tavily_calls == [("tavily-key", "question,alpha,beta")]


@pytest.mark.parametrize("enabled", [False, True])
def test_chat_normal_retrieval_uses_shared_web_search_decision(
    monkeypatch: pytest.MonkeyPatch,
    db: Session,
    dialog_pipeline_stubs: _PipelineProbe,
    enabled: bool,
) -> None:
    dialog_pipeline_stubs.dialog.prompt_config["tavily_api_key"] = " \ttavily-key\n "
    gate_calls = _patch_web_search_decision(monkeypatch, enabled)

    with pytest.raises(_GenerationReached):
        list(
            dialog_service.chat(
                dialog_pipeline_stubs.dialog,
                dialog_pipeline_stubs.messages,
                db,
                stream=False,
                internet=enabled,
            )
        )

    assert gate_calls == [
        (dialog_pipeline_stubs.dialog.prompt_config, enabled),
    ]
    assert len(dialog_pipeline_stubs.tavily_calls) == int(enabled)
    if enabled:
        assert dialog_pipeline_stubs.tavily_calls[0][0] == "tavily-key"
    assert dialog_pipeline_stubs.dialog.prompt_config["tavily_api_key"] == " \ttavily-key\n "


@pytest.mark.parametrize("enabled", [False, True])
async def test_async_chat_normal_retrieval_uses_shared_web_search_decision(
    monkeypatch: pytest.MonkeyPatch,
    async_db: AsyncSession,
    dialog_pipeline_stubs: _PipelineProbe,
    enabled: bool,
) -> None:
    dialog_pipeline_stubs.dialog.prompt_config["tavily_api_key"] = " \ttavily-key\n "
    gate_calls = _patch_web_search_decision(monkeypatch, enabled)

    with pytest.raises(_GenerationReached):
        async for _answer in dialog_service.async_chat(
            dialog_pipeline_stubs.dialog,
            dialog_pipeline_stubs.messages,
            async_db,
            stream=False,
            internet=enabled,
        ):
            pass

    assert gate_calls == [
        (dialog_pipeline_stubs.dialog.prompt_config, enabled),
    ]
    assert len(dialog_pipeline_stubs.tavily_calls) == int(enabled)
    if enabled:
        assert dialog_pipeline_stubs.tavily_calls[0][0] == "tavily-key"
    assert dialog_pipeline_stubs.dialog.prompt_config["tavily_api_key"] == " \ttavily-key\n "


@pytest.mark.parametrize("enabled", [False, True])
def test_chat_reasoner_receives_explicit_web_search_decision(
    monkeypatch: pytest.MonkeyPatch,
    db: Session,
    dialog_pipeline_stubs: _PipelineProbe,
    enabled: bool,
) -> None:
    captured: dict[str, Any] = {}
    gate_calls = _patch_web_search_decision(monkeypatch, enabled)

    def build_reasoner(
        _chat_mdl: Any,
        prompt_config: dict[str, Any],
        *args: Any,
        internet_enabled: bool,
        **kwargs: Any,
    ) -> NoReturn:
        captured["internet_enabled"] = internet_enabled
        captured["tavily_api_key"] = prompt_config.get("tavily_api_key")
        raise _ReasonerConstructed

    monkeypatch.setattr(dialog_service, "RAGTools", build_reasoner)

    with pytest.raises(_ReasonerConstructed):
        list(
            dialog_service.chat(
                dialog_pipeline_stubs.dialog,
                dialog_pipeline_stubs.messages,
                db,
                stream=False,
                internet=enabled,
                reasoning=True,
            )
        )

    assert gate_calls == [
        (dialog_pipeline_stubs.dialog.prompt_config, enabled),
    ]
    assert captured == {
        "internet_enabled": enabled,
        "tavily_api_key": "tavily-key",
    }


@pytest.mark.parametrize("enabled", [False, True])
async def test_async_chat_reasoner_receives_explicit_web_search_decision(
    monkeypatch: pytest.MonkeyPatch,
    async_db: AsyncSession,
    dialog_pipeline_stubs: _PipelineProbe,
    enabled: bool,
) -> None:
    captured: dict[str, Any] = {}
    gate_calls = _patch_web_search_decision(monkeypatch, enabled)

    def build_reasoner(
        _chat_mdl: Any,
        prompt_config: dict[str, Any],
        *args: Any,
        internet_enabled: bool,
        **kwargs: Any,
    ) -> NoReturn:
        captured["internet_enabled"] = internet_enabled
        captured["tavily_api_key"] = prompt_config.get("tavily_api_key")
        raise _ReasonerConstructed

    monkeypatch.setattr(dialog_service, "RAGTools", build_reasoner)

    with pytest.raises(_ReasonerConstructed):
        async for _answer in dialog_service.async_chat(
            dialog_pipeline_stubs.dialog,
            dialog_pipeline_stubs.messages,
            async_db,
            stream=False,
            internet=enabled,
            reasoning=True,
        ):
            pass

    assert gate_calls == [
        (dialog_pipeline_stubs.dialog.prompt_config, enabled),
    ]
    assert captured == {
        "internet_enabled": enabled,
        "tavily_api_key": "tavily-key",
    }


@pytest.mark.parametrize("stream", [False, True])
def test_sync_sql_chat_resolves_and_enriches_reference(monkeypatch: pytest.MonkeyPatch, db: Session, dialog_pipeline_stubs: _PipelineProbe, stream: bool) -> None:
    from api.db.services.doc_metadata_service import DocMetadataService

    probe = dialog_pipeline_stubs
    probe.dialog.prompt_config["reference_metadata"] = {"include": True, "fields": ["author"]}
    monkeypatch.setattr(dialog_service.KnowledgebaseService, "get_field_map", lambda *a: {"value": "Value"})

    async def sql(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"answer": "SQL answer", "reference": {"chunks": [{"kb_id": "kb-1", "doc_id": "doc"}]}}

    monkeypatch.setattr(dialog_service, "use_sql", sql)
    monkeypatch.setattr(DocMetadataService, "get_metadata_for_documents", lambda *a: {"doc": {"author": "Alice", "secret": "hidden"}})
    result = list(dialog_service.chat(probe.dialog, probe.messages, db, stream=stream))
    assert len(result) == 1 and result[0]["final"] is True
    assert result[0]["reference"]["chunks"][0]["document_metadata"] == {"author": "Alice"}


@pytest.mark.parametrize("engine", ["infinity", "elasticsearch", "oceanbase"])
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_sql_chat_rejects_invalid_dataset_scope(
    dialog_pipeline_stubs: _PipelineProbe, monkeypatch: pytest.MonkeyPatch, db: Session, async_db: AsyncSession, engine: str, asynchronous: bool
) -> None:
    from unittest.mock import Mock

    from common import resources

    probe = dialog_pipeline_stubs
    probe.dialog.kb_ids = ["abcdef0123456789abcdef0123456789' OR '1'='1"]
    monkeypatch.setattr(dialog_service.KnowledgebaseService, "get_field_map", lambda *a: {"value": "Value"})
    monkeypatch.setattr(dialog_service.settings, "DOC_ENGINE", engine)
    retrieve = Mock()
    monkeypatch.setitem(resources._state, "retriever", SimpleNamespace(sql_retrieval=retrieve))
    with pytest.raises(ValueError, match="Invalid kb_id format"):
        if asynchronous:
            _ = [item async for item in dialog_service.async_chat(probe.dialog, probe.messages, async_db, stream=False)]
        else:
            await asyncio.to_thread(lambda: list(dialog_service.chat(probe.dialog, probe.messages, db, stream=False)))
    retrieve.assert_not_called()


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_chat_retrieval_uses_ids_in_loaded_dataset_order(dialog_pipeline_stubs: _PipelineProbe, monkeypatch: pytest.MonkeyPatch, db: Session, async_db: AsyncSession, asynchronous: bool) -> None:
    from unittest.mock import AsyncMock

    probe = dialog_pipeline_stubs
    probe.dialog.kb_ids = ["a", "b"]
    rows = [SimpleNamespace(id=identifier, name="name-" + identifier, tenant_id="owner-" + identifier) for identifier in ("b", "a")]
    bundle = _PipelineBundle()
    monkeypatch.setattr(dialog_service, "get_models", lambda *_: (rows, bundle, None, bundle, None))
    monkeypatch.setattr(dialog_service, "label_question", lambda *_: {})
    fetch = AsyncMock(side_effect=_GenerationReached)
    monkeypatch.setattr(dialog_service.settings, "retriever", SimpleNamespace(retrieval=fetch))
    with pytest.raises(_GenerationReached):
        if asynchronous:
            async for _ in dialog_service.async_chat(probe.dialog, probe.messages, async_db, stream=False):
                pass
        else:
            await asyncio.to_thread(lambda: list(dialog_service.chat(probe.dialog, probe.messages, db, stream=False)))
    assert fetch.call_args.args[3:5] == (["owner-b", "owner-a"], ["name-b", "name-a"])
    assert fetch.call_args.kwargs["kb_ids"] == ["b", "a"]


@pytest.mark.parametrize(
    ("message", "answer"),
    [
        ("<START_DEEP_RESEARCH><br/>", "<retrieving>"),
        ("searching<br/>", "searching<br/>"),
        ("<END_DEEP_RESEARCH><br/>", "</retrieving>"),
    ],
)
def test_deep_research_uses_retrieval_envelopes(message: str, answer: str) -> None:
    assert dialog_service._deep_research_event_payload(message) == {
        "answer": answer,
        "reference": {},
        "audio_binary": None,
        "final": False,
    }


@pytest.mark.parametrize("requested, expected_depth", [(True, 3), (1, 1), (2, 2), (4, 4)])
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_deep_research_final_answer_keeps_independent_history(
    monkeypatch: pytest.MonkeyPatch,
    db: Session,
    async_db: AsyncSession,
    dialog_pipeline_stubs: _PipelineProbe,
    asynchronous: bool,
    requested: int | bool,
    expected_depth: int,
) -> None:
    from api.db.services.conversation_service import structure_answer

    async def research(
        self: Any,
        chunk_info: dict[str, Any],
        question: str,
        query: str,
        depth: int = 3,
        callback: Any = None,
    ) -> None:
        assert depth == expected_depth
        await callback("<START_DEEP_RESEARCH>")
        await callback("lookup")
        await callback("<END_DEEP_RESEARCH>")

    def chat_streamly(self: Any, *args: Any, **kwargs: Any) -> Iterator[str]:
        yield "<think>reason</think>Answer [ID:0]"

    async def async_streamly(self: Any, *args: Any, **kwargs: Any) -> AsyncIterator[str]:
        yield "<think>reason</think>Answer [ID:0]"

    monkeypatch.setattr(deep_research_module.RAGTools, "research", research)
    monkeypatch.setattr(_PipelineBundle, "chat_streamly", chat_streamly)
    monkeypatch.setattr(_PipelineBundle, "async_chat_streamly_delta", async_streamly)
    if asynchronous:
        events = [
            event
            async for event in dialog_service.async_chat(
                dialog_pipeline_stubs.dialog,
                dialog_pipeline_stubs.messages,
                async_db,
                reasoning=requested,
                stream=True,
            )
        ]
    else:
        # The legacy bridge owns its event loop; run it outside this async test loop.
        events = await asyncio.to_thread(
            lambda: list(
                dialog_service.chat(
                    dialog_pipeline_stubs.dialog,
                    dialog_pipeline_stubs.messages,
                    db,
                    reasoning=requested,
                    stream=True,
                )
            )
        )
    trace = "<retrieving>lookup<br/></retrieving>"
    assert [event["answer"] for event in events[:3]] == ["<retrieving>", "lookup<br/>", "</retrieving>"]
    assert all(not event.get("start_to_think") and not event.get("end_to_think") for event in events[:3])
    assert events[-1]["answer"] == trace + "<think>reason</think>Answer [ID:0]"
    if asynchronous:
        assert events[-1]["final"] is True
    conv = SimpleNamespace(message=[], reference=[{}])
    for event in events:
        structure_answer(conv, event, "message-1", "session-1")
    assert conv.message[-1]["content"] == events[-1]["answer"]
    assert conv.message[-1]["content"].count("<retrieving>") == 1
    assert conv.message[-1]["content"].count("<think>") == 1


async def test_nonstreaming_research_does_not_emit_progress(
    monkeypatch: pytest.MonkeyPatch,
    async_db: AsyncSession,
    dialog_pipeline_stubs: _PipelineProbe,
) -> None:
    async def research(
        self: Any,
        chunk_info: dict[str, Any],
        question: str,
        query: str,
        depth: int = 3,
        callback: Any = None,
    ) -> None:
        await callback("<START_DEEP_RESEARCH>")
        await callback("lookup")
        await callback("<END_DEEP_RESEARCH>")

    async def generate(self: Any, *args: Any, **kwargs: Any) -> str:
        return "<think>reason</think>Answer"

    monkeypatch.setattr(deep_research_module.RAGTools, "research", research)
    monkeypatch.setattr(_PipelineBundle, "async_chat", generate)
    events = [
        event
        async for event in dialog_service.async_chat(
            dialog_pipeline_stubs.dialog,
            dialog_pipeline_stubs.messages,
            async_db,
            reasoning=True,
            stream=False,
        )
    ]
    assert len(events) == 1
    assert events[0]["answer"] == "<think>reason</think>Answer"


@pytest.fixture(
    params=[
        ("Use {knowledge}", [], {}, "Use "),
        ("Use {knowledge}", [], {"knowledge": "caller"}, "Use caller"),
        ("Use {knowledge}", ["source"], {"knowledge": "caller"}, "Use \n------\nsource"),
        ("System", ["source"], {}, "System\n------\nsource"),
        ("System", [], {"knowledge": "caller"}, "System"),
        ("Now {date} / {date} {knowledge} {topic}", ["block {date}"], {"date": "forged", "topic": "value {date}"}, "Now __UTC__ / __UTC__ \n------\nblock {date} value {date}"),
    ],
)
def knowledge_prompt_case(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    dialog_pipeline_stubs: _PipelineProbe,
) -> dict[str, str]:
    template, blocks, kwargs, expected = request.param
    dialog_pipeline_stubs.dialog.prompt_config["system"] = template
    monkeypatch.setattr(dialog_service, "kb_prompt", lambda *args: blocks)

    def capture(messages: list[dict[str, Any]], budget: int) -> NoReturn:
        if "__UTC__" in expected:
            from datetime import UTC, datetime

            stamp = messages[0]["content"][4:23]
            assert abs((datetime.now(UTC) - datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)).total_seconds()) < 10
            assert messages[0]["content"] == expected.replace("__UTC__", stamp)
        else:
            assert messages[0]["content"] == expected
        raise _GenerationReached

    monkeypatch.setattr(dialog_service, "message_fit_in", capture)
    return kwargs


def test_chat_renders_knowledge(db: Session, dialog_pipeline_stubs: _PipelineProbe, knowledge_prompt_case: dict[str, str]) -> None:
    with pytest.raises(_GenerationReached):
        list(dialog_service.chat(dialog_pipeline_stubs.dialog, dialog_pipeline_stubs.messages, db, stream=False, **knowledge_prompt_case))


async def test_async_chat_renders_knowledge(async_db: AsyncSession, dialog_pipeline_stubs: _PipelineProbe, knowledge_prompt_case: dict[str, str]) -> None:
    with pytest.raises(_GenerationReached):
        async for _ in dialog_service.async_chat(dialog_pipeline_stubs.dialog, dialog_pipeline_stubs.messages, async_db, stream=False, **knowledge_prompt_case):
            pass


@pytest.mark.parametrize("overrides", [{}, {"citation_guidelines": "Custom guidance"}])
def test_citation_prompt_requires_actual_source_ids(overrides: dict[str, str]) -> None:
    from core.prompts.generator import citation_prompt

    prompt = citation_prompt(overrides)
    assert "actual chunk IDs from the provided knowledge blocks" in prompt
    if overrides:
        assert prompt.startswith("Custom guidance")


@pytest.fixture(params=["empty", "caller", "configured", "retrieved"])
def knowledge_answer_case(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, dialog_pipeline_stubs: _PipelineProbe) -> tuple[str, dict[str, str], list[str]]:
    """Run the complete prompt and citation code with a controlled model and retriever."""
    case = request.param
    prompts: list[str] = []
    supplied = {"knowledge": "caller"} if case in {"caller", "retrieved"} else {}
    answer = "answer [ID:0]" if case == "retrieved" else "answer"
    if case == "configured":
        dialog_pipeline_stubs.dialog.prompt_config["empty_response"] = '<abc> & &lt; 二 < 三\n<b title="a > b">none</b>'
    bundle = _PipelineBundle()
    kb = SimpleNamespace(id="kb-1", name="dataset", tenant_id="tenant-unit", parser_config={})
    monkeypatch.setattr(dialog_service, "get_models", lambda *_: ([kb], bundle, None, bundle, None))
    monkeypatch.setattr(dialog_service, "label_question", lambda *_: {})

    async def retrieval(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if case != "retrieved":
            return {"chunks": [], "doc_aggs": []}
        return {"chunks": [{"doc_id": "source", "chunk_id": "1", "content_with_weight": "retrieved", "vector": [1.0]}], "doc_aggs": [{"doc_id": "source"}]}

    monkeypatch.setattr(dialog_service.settings, "retriever", SimpleNamespace(retrieval=retrieval, retrieval_by_children=lambda chunks, *_: chunks))
    monkeypatch.setattr(dialog_service, "kb_prompt", lambda result, *_: [row["content_with_weight"] for row in result["chunks"]])

    def generate(self: _PipelineBundle, prompt: str, *args: Any, **kwargs: Any) -> str:
        prompts.append(prompt)
        return answer

    async def generate_async(self: _PipelineBundle, prompt: str, *args: Any, **kwargs: Any) -> str:
        return generate(self, prompt)

    def generate_stream(self: _PipelineBundle, prompt: str, *args: Any, **kwargs: Any) -> Iterator[str]:
        yield generate(self, prompt)

    async def generate_async_stream(self: _PipelineBundle, prompt: str, *args: Any, **kwargs: Any) -> AsyncIterator[str]:
        yield generate(self, prompt)

    monkeypatch.setattr(_PipelineBundle, "chat", generate)
    monkeypatch.setattr(_PipelineBundle, "async_chat", generate_async)
    monkeypatch.setattr(_PipelineBundle, "chat_streamly", generate_stream)
    monkeypatch.setattr(_PipelineBundle, "async_chat_streamly_delta", generate_async_stream)
    return case, supplied, prompts


def _assert_knowledge_answer(events: list[dict[str, Any]], case: str, prompts: list[str]) -> None:
    last = events[-1]
    if case == "configured":
        assert last["answer"] == '<abc> & &lt; 二 < 三\n<b title="a > b">none</b>' and not prompts
        assert last["reference"]["chunks"] == []
        return
    assert len(prompts) == 1
    if case == "retrieved":
        assert prompts[0].startswith("Use \n------\nretrieved") and "caller" not in prompts[0]
        assert last["answer"] == "answer [ID:0]"
        assert last["reference"]["doc_aggs"] == [{"doc_id": "source"}]
        assert last["reference"]["chunks"] == [{"doc_id": "source", "chunk_id": "1", "content_with_weight": "retrieved"}]
    else:
        assert prompts[0] == ("Use caller" if case == "caller" else "Use ")
        assert last["answer"] == "answer" and last["reference"] == []


@pytest.mark.parametrize("stream", [False, True])
def test_chat_knowledge_answer(db: Session, dialog_pipeline_stubs: _PipelineProbe, knowledge_answer_case: tuple[str, dict[str, str], list[str]], stream: bool) -> None:
    case, supplied, prompts = knowledge_answer_case
    events = list(dialog_service.chat(dialog_pipeline_stubs.dialog, dialog_pipeline_stubs.messages, db, stream=stream, **supplied))
    _assert_knowledge_answer(events, case, prompts)
    if case == "configured":
        assert [event["final"] for event in events] == ([False, True] if stream else [True])
        if stream:
            assert events[0] == {"answer": '<abc> & &lt; 二 < 三\n<b title="a > b">none</b>', "reference": {}, "final": False}
        assert "### Query:" in events[-1]["prompt"]


@pytest.mark.parametrize("stream", [False, True])
async def test_async_chat_knowledge_answer(async_db: AsyncSession, dialog_pipeline_stubs: _PipelineProbe, knowledge_answer_case: tuple[str, dict[str, str], list[str]], stream: bool) -> None:
    case, supplied, prompts = knowledge_answer_case
    events = [event async for event in dialog_service.async_chat(dialog_pipeline_stubs.dialog, dialog_pipeline_stubs.messages, async_db, stream=stream, **supplied)]
    _assert_knowledge_answer(events, case, prompts)
    if case == "configured":
        assert [event["final"] for event in events] == ([False, True] if stream else [True])
        if stream:
            assert events[0] == {"answer": '<abc> & &lt; 二 < 三\n<b title="a > b">none</b>', "reference": {}, "final": False}
        assert "### Query:" in events[-1]["prompt"]
    if stream:
        assert events[-1]["final"] is True


@pytest.mark.parametrize(
    "setting,requested,expected",
    [(True, 0, 0), (False, 1, 1), (True, 2, 2), (None, 3, 3), (True, 4, 4), (True, None, 3), (True, False, 3), (False, True, 3), (False, None, 0), (2, None, 2)],
)
def test_per_turn_research_depth(setting: object, requested: object, expected: int) -> None:
    assert dialog_service._research_depth(setting, requested) == expected


@pytest.mark.parametrize("depth,expected_lookups,expected_plans", [(1, 1, 0), (2, 4, 1), (3, 5, 1), (4, 7, 1)])
async def test_research_depth_bounds_real_retrieval_and_planning(monkeypatch: pytest.MonkeyPatch, depth: int, expected_lookups: int, expected_plans: int) -> None:
    lookups: list[str] = []
    checks: list[str] = []
    plans: list[str] = []

    async def retrieve(question: str, **options: Any) -> dict[str, Any]:
        lookups.append(question)
        return {"total": 1, "chunks": [{"chunk_id": question, "kb_id": "kb", "doc_id": "doc", "content_with_weight": question}], "doc_aggs": []}

    async def decide(system: str, data: dict[str, Any]) -> str:
        if "Classify" in system:
            return '{"requires_decomposition":true}'
        if "Plan evidence" in system:
            plans.append(data["question"])
            return json.dumps({"claims": [{"query": f"q.{i}"} for i in range(20)]})
        if "Collect sources" in system:
            return json.dumps({"tool": "hybrid_search", "arguments": {"query": data["query"]}})
        assert "Check whether" in system
        checks.append(data["question"])
        return '{"supported":[],"missing":[]}'

    reasoner = deep_research_module.RAGTools(_PipelineBundle(), {}, partial(retrieve, kb_ids=["kb"], kb_names=["name"], tenant_id=["tenant"]))
    monkeypatch.setattr(reasoner, "ask", decide)
    result: dict[str, Any] = {"total": 0, "chunks": [], "doc_aggs": []}
    events = [event async for event in dialog_service._deep_research_events(reasoner, result, "q", depth=depth)]
    assert events[0].startswith("<START_DEEP_RESEARCH>") and events[-1].startswith("<END_DEEP_RESEARCH>")
    assert len(lookups) == len(result["chunks"]) == result["total"] == expected_lookups
    assert len(plans) == len(checks) == expected_plans


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_explicit_zero_uses_ordinary_retrieval_without_changing_chat(
    monkeypatch: pytest.MonkeyPatch,
    db: Session,
    async_db: AsyncSession,
    dialog_pipeline_stubs: _PipelineProbe,
    asynchronous: bool,
) -> None:
    dialog = dialog_pipeline_stubs.dialog
    dialog.prompt_config["reasoning"] = True
    messages = dialog_pipeline_stubs.messages

    def unexpected(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("an explicit zero must override the persisted switch")

    monkeypatch.setattr(dialog_service, "RAGTools", unexpected)
    with pytest.raises(_GenerationReached):
        if asynchronous:
            async for _ in dialog_service.async_chat(dialog, messages, async_db, reasoning=0, stream=False):
                pass
        else:
            await asyncio.to_thread(lambda: list(dialog_service.chat(dialog, messages, db, reasoning=0, stream=False)))
    assert dialog.prompt_config["reasoning"] is True


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("selected", [False, True])
async def test_research_both_entrypoints_plan_and_cite_without_sql_shortcut(
    monkeypatch: pytest.MonkeyPatch,
    db: Session,
    async_db: AsyncSession,
    dialog_pipeline_stubs: _PipelineProbe,
    asynchronous: bool,
    selected: bool,
) -> None:
    from core.prompts.generator import kb_prompt

    scope = {"doc_ids": "source"} if selected else {}
    probe = dialog_pipeline_stubs
    probe.messages.insert(0, {"role": "assistant", "content": "<retrieving>obsolete search</retrieving>Previous [ID:9]"})
    monkeypatch.setattr(dialog_service, "kb_prompt", kb_prompt)
    monkeypatch.setattr(dialog_service.KnowledgebaseService, "get_field_map", lambda *_: {"value": "Value"})
    queries: list[str] = []
    prompts: list[str] = []

    async def reject_sql(*args: Any, **kwargs: Any) -> NoReturn:
        raise AssertionError("Reasoning must not short-circuit on an unrelated table")

    async def retrieve(**kwargs: Any) -> dict[str, Any]:
        queries.append(kwargs["question"])
        assert kwargs["kb_ids"] == ["kb-1"] and kwargs["tenant_id"] == ["tenant-unit"]
        assert kwargs["doc_ids"] == (["source"] if selected else None) and kwargs["search_mode"] == {"sparse": {}}
        chunk = {"kb_id": "kb-1", "doc_id": "source", "docnm_kwd": "source.txt", "chunk_id": "retained", "content_with_weight": "blue notebook", "vector": [0.42]}
        return {"chunks": [chunk], "doc_aggs": [{"doc_id": "source"}], "total": 1}

    def respond(self: Any, system: str, history: list[dict[str, Any]], config: dict[str, Any], **kwargs: Any) -> str:
        prompts.append(system)
        assert "obsolete search" not in str(history) and "[ID:9]" not in str(history)
        if "Classify this retrieval" in system:
            assert kwargs["allow_tools"] is False
            return '{"question_type":"comparative","requires_decomposition":true}'
        if "Plan evidence" in system:
            return '{"claims":[{"question":"What colour?","query":"colour"}]}'
        if "Check whether" in system:
            return '{"supported":[0],"evidence":[0],"missing":[]}'
        assert "blue notebook" in system and "Previous" in str(history) and history[-1]["content"] == "question"
        return "Blue [ID:0]"

    async def respond_async(self: Any, *args: Any, **kwargs: Any) -> str:
        return respond(self, *args, **kwargs)

    monkeypatch.setattr(dialog_service.settings.retriever, "retrieval", retrieve)
    monkeypatch.setattr(dialog_service, "use_sql", reject_sql)
    monkeypatch.setattr(_PipelineBundle, "chat", respond)
    monkeypatch.setattr(_PipelineBundle, "async_chat", respond_async)
    if asynchronous:
        result = [event async for event in dialog_service.async_chat(probe.dialog, probe.messages, async_db, stream=False, reasoning=2, **scope)]
    else:
        result = await asyncio.to_thread(lambda: list(dialog_service.chat(probe.dialog, probe.messages, db, stream=False, reasoning=2, **scope)))
    assert queries == ["question", "colour"] and len(prompts) == 4
    assert len(result) == 1 and result[0]["answer"] == "Blue [ID:0]"
    assert len(result[0]["reference"]["chunks"]) == 1 and "vector" not in result[0]["reference"]["chunks"][0]


def test_research_citation_pool_matches_the_excerpt_budget() -> None:
    chunks = [{"doc_id": value, "docnm_kwd": "source", "content_with_weight": "word " * 500} for value in ("first", "second")]
    data: dict[str, Any] = {"chunks": chunks, "doc_aggs": [{"doc_id": "first"}, {"doc_id": "second"}]}
    sent = dialog_service._research_knowledge(data, 180)
    assert len(sent) == 1 and dialog_service.num_tokens_from_string(sent[0]) <= 117 and "word" in sent[0]
    assert len(data["chunks"]) == 1 and data["doc_aggs"] == [{"doc_id": "first"}]


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("on_message", [False, True])
@pytest.mark.parametrize("doc_ids", ["d1,d2", ""])
async def test_chat_document_scope_blocks_unfiltered_table_toc_and_graph(
    dialog_pipeline_stubs: _PipelineProbe, monkeypatch: pytest.MonkeyPatch, db: Session, async_db: AsyncSession, asynchronous: bool, doc_ids: str, on_message: bool
) -> None:
    from unittest.mock import AsyncMock

    probe = dialog_pipeline_stubs
    probe.dialog.prompt_config.update(toc_enhance=True, use_kg=True, empty_response="No selected document matched.")
    # The question's own selection, or the request's.
    scope = {} if on_message else {"doc_ids": doc_ids}
    messages = [*probe.messages[:-1], {**probe.messages[-1], **({"doc_ids": [part for part in doc_ids.split(",") if part]} if on_message else {})}]
    fetch = AsyncMock(return_value={"chunks": [], "doc_aggs": []})
    selected = doc_ids.split(",") if doc_ids else []
    # A table miss may fall through to retrieval. An empty selection must
    # never reach SQL, and both paths must honor the same document IDs.
    sql = AsyncMock(return_value=None)
    monkeypatch.setattr(dialog_service, "use_sql", sql)
    monkeypatch.setattr(dialog_service.KnowledgebaseService, "get_field_map", classmethod(lambda *_: {"raw": "string"}))
    monkeypatch.setattr(dialog_service, "label_question", lambda *_: {})
    monkeypatch.setattr(dialog_service.settings, "retriever", SimpleNamespace(retrieval=fetch, retrieval_by_children=lambda chunks, *_: chunks))
    if asynchronous:
        responses = [item async for item in dialog_service.async_chat(probe.dialog, messages, async_db, stream=False, internet=False, **scope)]
    else:
        responses = await asyncio.to_thread(lambda: list(dialog_service.chat(probe.dialog, messages, db, stream=False, internet=False, **scope)))
    assert len(responses) == 1 and responses[0]["answer"] == "No selected document matched."
    if selected:
        sql.assert_awaited_once()
        assert sql.await_args.kwargs["doc_ids"] == selected
    else:
        sql.assert_not_awaited()
    fetch.assert_awaited_once()
    assert fetch.await_args.kwargs["doc_ids"] == selected


@pytest.mark.parametrize("key", [" ", "\t\n", None, True, 1, ["key"], {"key": "non-string"}])
def test_chat_search_requires_a_nonempty_text_key(key: object) -> None:
    assert not dialog_service._should_use_web_search({"tavily_api_key": key}, True)
