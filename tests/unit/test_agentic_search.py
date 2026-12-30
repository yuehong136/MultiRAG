"""Turn-local planning, tool capability, evidence, cancellation and failure."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest

from api.db.services.dialog_service import _deep_research_events
from common import settings
from core.advanced_rag import RAGTools, agentic_rag
from core.advanced_rag.harness.agent import ResearchToolSession
from core.advanced_rag.harness.config import THINKING_MODES, get_mode
from core.advanced_rag.harness.route import _extract_json
from core.advanced_rag.harness.tools.gating import get_gated_tools
from core.advanced_rag.harness.types import ClaimTarget, Row


def empty() -> Row:
    return {"chunks": [], "doc_aggs": [], "total": 0}


def evidence(query: str, *, dataset: str = "dataset", doc: str = "doc") -> Row:
    return {
        "chunks": [{"chunk_id": query, "kb_id": dataset, "doc_id": doc, "content_with_weight": f"Evidence of {query}"}],
        "doc_aggs": [{"doc_id": doc}],
        "total": 1,
    }


class Model:
    """No network; the actual planner and JSON tool loop consume these decisions."""

    max_length = 16000
    is_tools = False

    def __init__(self) -> None:
        self.plans = [["first", "second"]]
        self.checks = [{"supported": [0, 1], "evidence": [0, 1]}]
        self.requests: list[Row] = []

    async def async_chat(self, system: str, messages: list[Row], params: Row, *, allow_tools: bool) -> str:
        assert not allow_tools
        assert params == {"temperature": 0}
        data = json.loads(messages[0]["content"])
        self.requests.append(data)
        if system.startswith("Classify"):
            return '{"question_type":"comparative","requires_decomposition":true}'
        if system.startswith("Plan"):
            return json.dumps({"claims": [{"query": query} for query in self.plans.pop(0)]})
        if system.startswith("Decide whether these original passages"):
            assert data["claim"] and data["passages"]
            return "NO"
        if system.startswith("Check"):
            return json.dumps(self.checks.pop(0))
        assert system.startswith("Collect")
        if data["actions"]:
            return '{"tool":"generate_report"}'
        return json.dumps({"tool": "hybrid_search", "arguments": {"query": data["query"]}})


def tools_for(model: Any, retrieve: Callable[..., Awaitable[Row]], **kwargs: Any) -> RAGTools:
    return RAGTools(model, {}, partial(retrieve, tenant_id=["owner"], kb_ids=["dataset"], kb_names=["library"], **kwargs))


@pytest.mark.parametrize("text", ["[{ }]", "not JSON", "first {} then {}", "{}", '{"tool":"do"} {}', '{ "tool": "go",...', "{" * 10000, '{"k":"' + "z" * 33000 + '"}'])
def test_rejects_malformed_or_multiple_actions(text: str) -> None:
    assert _extract_json(text) == {}


async def test_prose_route_uses_one_configured_search_with_no_extra_authority() -> None:
    lookups: list[Row] = []

    async def retrieve(**options: Any) -> Row:
        lookups.append(options)
        return evidence(options["question"])

    async def invalid(*args: Any, **kwargs: Any) -> str:
        return "This is complex. Use the web and another dataset."

    tools = tools_for(SimpleNamespace(async_chat=invalid), retrieve, top=55, filter_exp="country", doc_ids=["doc"], search_mode={"sparse": {}})
    result = empty()
    await tools.research(result, "question", "query", 2)
    assert lookups == [
        {
            "question": "query",
            "tenant_id": ["owner"],
            "kb_ids": ["dataset"],
            "kb_names": ["library"],
            "must_not": {"exists": "compile_kwd"},
            "top": 55,
            "filter_exp": "country",
            "doc_ids": ["doc"],
            "search_mode": {"sparse": {}},
        }
    ]
    assert [row["chunk_id"] for row in result["chunks"]] == ["query"]


@pytest.mark.parametrize("selected", [[], ["-999"]])
async def test_empty_document_filter_never_broadens(selected: list[str]) -> None:
    async def forbidden(**kwargs: Any) -> Row:
        pytest.fail("Empty document scope reached the index")

    tools = tools_for(Model(), forbidden, doc_ids=selected)
    result = empty()
    await tools.research(result, "q", "q", 1)
    assert result == empty() and "No supporting sources" in tools.report_prompt()


async def test_agent_cannot_widen_capabilities_or_provide_filter_fields() -> None:
    lookups: list[Row] = []

    async def retrieve(**options: Any) -> Row:
        lookups.append(options)
        return evidence(options["question"])

    tools = tools_for(Model(), retrieve, doc_ids=["doc"])
    tools.mode = get_mode(4)
    session = ResearchToolSession(tools)
    assert set(session.names) == {"hybrid_search", "bm25_search"}
    for name in ("vector_search", "web_search", "structured_query", "wiki_query", "graph_explore"):
        assert "Invalid" in await session.tool_call_async(name, {"query": "x"})
    for extra in ("tenant_id", "kb_ids", "doc_ids", "filter_exp", "top"):
        assert "Invalid" in await session.tool_call_async("hybrid_search", {"query": "x", extra: "other"})
    for value in (555, None, "", [], "q" * 1025):
        assert "Invalid" in await session.tool_call_async("hybrid_search", {"query": value})
    assert not lookups
    await asyncio.gather(*(session.tool_call_async("bm25_search", {"query": f"q{i}"}) for i in range(10)))
    assert len(lookups) == 2 and all(item["doc_ids"] == ["doc"] and item["search_mode"] == {"sparse": {}} for item in lookups)
    assert await tools.lookup("q", docs=["different"]) == empty()
    with pytest.raises(PermissionError):
        await tools.lookup("q", kb="other")


@pytest.mark.parametrize("dataset,doc", [("other", "doc"), ("dataset", "outside")])
async def test_unexpected_index_binding_denied_before_planning(dataset: str, doc: str) -> None:
    async def retrieve(**options: Any) -> Row:
        return evidence("unavailable", dataset=dataset, doc=doc)

    model = Model()
    tools = tools_for(model, retrieve, doc_ids=["doc"])
    result = empty()
    events = _deep_research_events(tools, result, "question", depth=3)
    with pytest.raises(PermissionError):
        async for _ in events:
            pass
    assert len(model.requests) == 1 and result == empty()


async def test_ordered_parallel_claims_are_isolated_and_replan_only_for_missing_evidence() -> None:
    barrier = asyncio.Event()
    finished: list[str] = []

    async def retrieve(question: str, **options: Any) -> Row:
        if question == "first":
            await asyncio.wait_for(barrier.wait(), 2)
        if question == "second":
            barrier.set()
        finished.append(question)
        return evidence(question)

    model = Model()
    model.plans = [["first", "second", "first"], ["second", "third"]]
    model.checks.insert(0, {"supported": [0], "evidence": [0], "missing": ["third"]})
    tools = tools_for(model, retrieve)
    result = empty()
    await tools.research(result, "original", "seed", 4)
    assert finished == ["seed", "second", "first", "third"]
    assert [row["chunk_id"] for row in result["chunks"]] == ["seed", "first", "second", "third"]
    assert tools.outcome == "sufficient" and result["doc_aggs"] == [{"doc_id": "doc"}]
    assert [r["missing"] for r in model.requests if "max_claims" in r] == [[], ["third"]]
    assert all([c["chunk_id"] for c in r["evidence"]] == ["seed"] for r in model.requests if r.get("query") in ("first", "second"))


async def test_recent_history_excludes_stale_ids_progress_and_tool_output() -> None:
    async def retrieve(question: str, **kwargs: Any) -> Row:
        return evidence(question)

    messages = [
        {"role": "system", "content": "hidden"},
        {"role": "assistant", "content": "<retrieving>hidden</retrieving><think>hidden</think>Prior [ID:17]"},
        {"role": "tool", "content": "hidden"},
        {"role": "user", "content": "now"},
    ]
    model = Model()
    model.checks = [{"supported": [0, 1], "evidence": [55, False]}]
    tools = RAGTools(model, {}, partial(retrieve), messages=messages)
    await tools.research(empty(), "now", "now", 2)
    assert model.requests[0]["history"] == [{"role": "assistant", "content": "Prior"}]
    assert "hidden" not in str(model.requests)
    assert messages[1]["content"].endswith("[ID:17]")
    assert tools.outcome == "insufficient" and "unverified" in tools.report_prompt()


@pytest.mark.parametrize(("key", "enabled"), [("configured", False), ("", True), ("  ", True), (None, True), (True, True)])
async def test_web_search_requires_opt_in_and_a_real_key(key: object, enabled: bool) -> None:
    tools = RAGTools(Model(), {"tavily_api_key": key}, internet_enabled=enabled, messages=[{"role": "user", "content": "original"}])
    for level in (1, 2, 3, 4):
        tools.mode = get_mode(level)
        assert "web_search" not in get_gated_tools(tools, False)
        assert "web_search" not in get_gated_tools(tools, True, has_claim=True)
    assert not (await tools.web())["chunks"]


async def test_web_only_receives_explicit_current_question_once(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []

    class Controlled:
        def __init__(self, key: str) -> None:
            assert key == "configured"

        def retrieve_chunks(self, question: str) -> Row:
            sent.append(question)
            return evidence("public")

    monkeypatch.setattr(agentic_rag, "Tavily", Controlled)
    tools = RAGTools(Model(), {"tavily_api_key": " configured "}, internet_enabled=True, messages=[{"role": "user", "content": "original"}])
    await asyncio.gather(tools.web(), tools.web())
    assert sent == ["original"]
    assert set(get_gated_tools(tools, False)) == {"web_search"}
    for level in (3, 4):
        tools.mode = get_mode(level)
        session = ResearchToolSession(tools, ClaimTarget("Question", "original"))
        assert "web_search" in session.names
        assert "public" in await session.tool_call_async("web_search", {"query": "private document context"})
        assert sent == ["original"]


async def test_claim_failure_drains_sibling_and_never_publishes_failed_results() -> None:
    started = asyncio.Event()
    closed = asyncio.Event()

    async def retrieve(question: str, **kwargs: Any) -> Row:
        if question == "first":
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
        if question == "second":
            await asyncio.wait_for(started.wait(), 2)
            raise RuntimeError("index unavailable")
        return evidence(question)

    result = empty()
    with pytest.raises(RuntimeError, match="index unavailable"):
        await tools_for(Model(), retrieve).research(result, "seed", "seed", 3)
    assert closed.is_set()
    assert [c["chunk_id"] for c in result["chunks"]] == ["seed"]


async def test_cancel_one_of_two_concurrent_requests_closes_only_owned_tasks() -> None:
    pending = asyncio.Event()
    closed: list[str] = []
    started: list[str] = []

    async def slow(question: str, **kwargs: Any) -> Row:
        if question == "seed":
            return evidence(question)
        started.append(question)
        if len(started) == 2:
            pending.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.append(question)
        raise AssertionError("slow search not cancelled")

    async def fast(question: str, **kwargs: Any) -> Row:
        return evidence("independent")

    events = _deep_research_events(tools_for(Model(), slow), empty(), "seed")
    assert (await anext(events)).startswith("<START_DEEP_RESEARCH>")
    await asyncio.wait_for(pending.wait(), 2)
    result = empty()
    await asyncio.gather(events.aclose(), tools_for(Model(), fast).research(result, "query", "query", 1))
    assert sorted(closed) == ["first", "second"]
    assert [c["chunk_id"] for c in result["chunks"]] == ["independent"]


async def test_deadline_preserves_seed_but_never_masks_provider_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow(question: str, **kwargs: Any) -> Row:
        if question == "seed":
            return evidence(question)
        await asyncio.Event().wait()
        raise AssertionError("search not cancelled")

    model = Model()
    tools = tools_for(model, slow)
    monkeypatch.setitem(THINKING_MODES, "high", replace(get_mode(3), timeout_seconds=1))
    result = empty()
    await asyncio.wait_for(tools.research(result, "seed", "seed", 3), 2)
    assert tools.outcome == "partial" and len(result["chunks"]) == 1

    async def unavailable(**kwargs: Any) -> Row:
        raise TimeoutError("provider failed")

    with pytest.raises(TimeoutError, match="provider failed"):
        await tools_for(Model(), unavailable).research(empty(), "seed", "seed", 1)


@pytest.mark.parametrize(
    "kind,name,level",
    [
        ("dataset_nav", "dataset_navigation_by_tree", 3),
        ("tree", "ontology_navigate", 3),
        ("raptor", "ontology_navigate", 3),
        ("page_index", "ontology_navigate", 3),
        ("hypergraph", "graph_explore", 3),
        ("mind_map", "mindmap_navigate", 4),
        ("wiki_page", "wiki_query", 4),
    ],
)
async def test_navigation_resolves_only_selected_original_sources(monkeypatch: pytest.MonkeyPatch, kind: str, name: str, level: int) -> None:
    seen: list[Row] = []

    async def retrieve(**kwargs: Any) -> Row:
        seen.append(kwargs)
        return evidence("original")

    monkeypatch.setitem(vars(settings), "docStoreConn", SimpleNamespace(db_type=lambda: "elasticsearch"))
    rows = [{"id": doc, "kb_id": "dataset", "doc_id": doc, "compile_kwd": kind, "content_with_weight": "entries", "compilation_template_ids": [doc]} for doc in ("doc", "excluded")]
    if name == "graph_explore":
        for row in rows:
            row["source_chunk_ids"] = ["original"]
    tools = RAGTools(Model(), {}, partial(retrieve, tenant_id=["owner"], kb_ids=["dataset"], kb_names=["library"], doc_ids=["doc"]), compilation={"dataset": rows})
    tools.mode = get_mode(level)
    assert [r["doc_id"] for r in tools.compilation["dataset"]] == ["doc"]
    session = ResearchToolSession(tools, ClaimTarget("Where?", "entries"))
    assert name in session.names
    assert "toc_navigate" not in session.names and "page_index_navigate" not in session.names
    field = "topic" if name in {"ontology_navigate", "mindmap_navigate", "dataset_navigation_by_tree"} else "query"
    assert "original" in await session.tool_call_async(name, {field: "entries"})
    assert seen[0]["doc_ids"] == ["doc"] and seen[0]["tenant_id"] == ["owner"]
    assert session.result["chunks"][0]["chunk_id"] == "original"


async def test_structured_lookup_uses_only_server_sql_results_and_rechecks_doc_scope() -> None:
    queries: list[str] = []

    scopes: list[list[str] | None] = []

    async def query(question: str, *, doc_ids: list[str] | None) -> Row:
        scopes.append(doc_ids)
        queries.append(question)
        return {"answer": "Not source text", "reference": {"chunks": [{"kb_id": "dataset", "doc_id": "doc"}, {"kb_id": "foreign", "doc_id": "other"}]}}

    async def retrieve(**kwargs: Any) -> Row:
        assert kwargs["doc_ids"] == ["doc"]
        return evidence("from source")

    tools = RAGTools(Model(), {}, partial(retrieve, kb_ids=["dataset"], kb_names=["name"], tenant_id=["owner"]), sql=query)
    tools.mode = get_mode(4)
    session = ResearchToolSession(tools)
    result = await session.tool_call_async("structured_query", {"query": "What was the total?"})
    assert "from source" in result and "Not source text" not in result and len(queries) == 1
    assert scopes == [None]
    selected = ["doc", "doc"]
    bounded = RAGTools(Model(), {}, partial(retrieve, kb_ids=["dataset"], kb_names=["name"], tenant_id=["owner"], doc_ids=selected), sql=query)
    selected.append("foreign")
    bounded.mode = get_mode(4)
    assert "from source" in await ResearchToolSession(bounded).tool_call_async("structured_query", {"query": "What was the total?"})
    assert scopes == [None, ["doc"]]
    for denied in ([], ["-999"]):
        empty = RAGTools(Model(), {}, partial(retrieve, kb_ids=["dataset"], kb_names=["name"], tenant_id=["owner"], doc_ids=denied), sql=query)
        empty.mode = get_mode(4)
        assert "structured_query" not in ResearchToolSession(empty).names
    restricted = RAGTools(Model(), {}, partial(retrieve, doc_ids=["doc"]), sql=query)
    restricted.mode = get_mode(4)
    assert "structured_query" not in ResearchToolSession(restricted).names


async def test_inspectors_remain_within_the_presented_documents() -> None:
    tools = RAGTools(Model(), {})
    tools.mode = get_mode(4)
    for index in range(5):
        tools.merge(tools.kbinfos, evidence(str(index), doc="other" if index % 2 else "doc"))
    before = json.dumps(tools.kbinfos)
    session = ResearchToolSession(tools)
    context = json.loads(await session.tool_call_async("inspector_open_context", {"chunk_id": "2"}))
    assert [r["chunk_id"] for r in context] == ["0", "2", "4"]
    adjacent = json.loads(await session.tool_call_async("inspector_request_adjacent", {"chunk_id": "2", "direction": "next"}))
    assert [r["chunk_id"] for r in adjacent] == ["4"]
    session = ResearchToolSession(tools)
    compare = json.loads(await session.tool_call_async("inspector_compare", {"chunk_ids": ["2", "1", "unknown"]}))
    assert [r["chunk_id"] for r in compare] == ["1", "2"]
    matched = json.loads(await session.tool_call_async("inspector_grep_within", {"doc_id": "other", "pattern": "of 3"}))
    assert [r["chunk_id"] for r in matched] == ["3"]
    assert json.dumps(tools.kbinfos) == before


async def test_callback_failure_before_first_event_never_hangs(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("before callbacks")

    tools = RAGTools(Model(), {})
    monkeypatch.setattr(tools, "research", fail)
    with pytest.raises(RuntimeError, match="before callbacks"):
        await asyncio.wait_for(anext(_deep_research_events(tools, empty(), "query")), 1)


async def test_catalog_search_is_gated_by_published_structures_and_narrows_original_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    observed: list[Row] = []

    async def retrieve(**options: Any) -> Row:
        observed.append(options)
        rows = evidence("source", doc="chapter")
        rows["chunks"][0].update(content_with_weight="Energy costs", positions=[[1, 2, 3, 4, 5]])
        RAGTools.merge(rows, evidence("discard", doc="summary"))
        return rows

    monkeypatch.setitem(vars(settings), "docStoreConn", SimpleNamespace(db_type=lambda: "elasticsearch"))
    manifests = [
        {"id": doc, "kb_id": "dataset", "doc_id": doc, "compile_kwd": kind, "content_with_weight": "Annual costs", "compilation_template_ids": [doc]}
        for doc, kind in [("chapter", "page_index"), ("summary", "tree")]
    ]
    tools = RAGTools(Model(), {}, partial(retrieve, tenant_id=["owner"], kb_ids=["dataset"], kb_names=["library"]), compilation={"dataset": manifests})
    session = ResearchToolSession(tools)
    assert session.names.count("ontology_navigate") == 1
    spec = next(item["function"]["parameters"] for item in session.schemas if item["function"]["name"] == "ontology_navigate")
    assert spec["required"] == ["topic"] and set(spec["properties"]) == {"topic", "keywords"} and not spec["additionalProperties"]
    for invalid in ({"topic": "annual", "doc_scope": ["chapter"]}, {"topic": "annual", "keywords": [1]}, {"keywords": "energy"}):
        assert "Invalid" in await session.tool_call_async("ontology_navigate", invalid)
    assert not observed
    text = await session.tool_call_async("ontology_navigate", {"topic": "annual", "keywords": "other, ENERGY"})
    assert "Energy costs" in text and "discard" not in text
    assert observed[0]["question"] == "annual other, ENERGY"
    assert set(observed[0]["doc_ids"]) == {"chapter", "summary"}
    assert session.result["doc_aggs"] == [{"doc_id": "chapter"}]
    assert session.result["chunks"][0]["positions"] == [[1, 2, 3, 4, 5]]


async def test_turn_cache_coalesces_concurrent_queries_and_keeps_scopes_and_results_private() -> None:
    lookups: list[Row] = []

    async def retrieve(**kwargs: Any) -> Row:
        lookups.append(kwargs)
        await asyncio.sleep(0)
        return evidence("source", dataset=kwargs["kb_ids"][0], doc=kwargs.get("doc_ids", ["default"])[0])

    retriever = partial(retrieve, tenant_id=["owner", "team"], kb_ids=["dataset", "other"], kb_names=["one", "two"])
    tools = RAGTools(Model(), {}, retriever)
    first, second = await asyncio.gather(tools.lookup("Mixed case", kb="dataset", docs=["a", "b"]), tools.lookup(" mixed  CASE ", kb="dataset", docs=["b", "a"]))
    assert len(lookups) == 1 and first == second
    first["chunks"][0]["chunk_id"] = "changed"
    assert second["chunks"][0]["chunk_id"] == "source"
    assert await tools.lookup("mixed case", kb="dataset", docs=["a", "b"]) == second
    await tools.lookup("mixed case", kb="other", docs=["a", "b"])
    await tools.lookup("mixed case", kb="dataset", docs=["a"])
    await tools.lookup("mixed case", kb="dataset", docs=["a", "b"], mode="sparse")
    await tools.lookup("mixed case", kb="dataset")
    await RAGTools(Model(), {}, retriever).lookup("mixed case", kb="dataset", docs=["a", "b"])
    assert len(lookups) == 6


async def test_unsuccessful_retrieval_does_not_poison_equal_queries() -> None:
    attempts = 0

    async def retrieve(**kwargs: Any) -> Row:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient")
        return evidence("source", doc="disallowed" if attempts == 2 else "doc")

    tools = tools_for(Model(), retrieve, doc_ids=["doc"])
    with pytest.raises(RuntimeError, match="transient"):
        await tools.lookup("retry")
    with pytest.raises(PermissionError):
        await tools.lookup("retry")
    assert await tools.lookup("retry") == evidence("source")
    assert attempts == 3
