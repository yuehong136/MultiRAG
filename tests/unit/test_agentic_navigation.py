"""Published topology narrows evidence; it never grants access to new documents."""

import asyncio
import json
from functools import partial
from types import SimpleNamespace
from typing import Any

import pytest

from common import settings
from core.advanced_rag import RAGTools
from core.advanced_rag.harness.agent import ResearchToolSession, research_agent_loop
from core.advanced_rag.harness.config import get_mode
from core.advanced_rag.harness.tools.exploration import wiki_query
from core.advanced_rag.harness.tools.navigation import dataset_navigation_by_tree, ontology_navigate
from core.advanced_rag.harness.types import ClaimTarget, Row
from core.advanced_rag.knowlege_compile.dataset_nav import navigation_groups, search_dataset_nav
from core.utils.compilation_index import CompilationIndex


@pytest.fixture(autouse=True)
def local_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(vars(settings), "docStoreConn", SimpleNamespace(db_type=lambda: "elasticsearch"))


def published(key: str, kind: str, **extra: Any) -> Row:
    return {"id": key, "compile_kwd": kind, "doc_id": "book", "kb_id": "kb", "compilation_template_ids": ["default"], **extra}


class Turn:
    def __init__(self, rows: list[Row], docs: list[str] | None = None, embedding: Any = None) -> None:
        self.calls: list[Row] = []
        self.prompts: list[Row] = []
        self.answers: list[Row] = []
        self.texts = {"origin": "River port", "next": "Bridge crossing", "edge": "Connection", "far": "Pier"}
        lookup = partial(self.retrieve, tenant_id=["owner"], kb_ids=["kb"], kb_names=["library"], doc_ids=docs, embd_mdl=embedding, filter_exp="access")
        self.tools = RAGTools(self, {}, lookup, reader_id="member", compilation={"kb": rows})
        self.tools.mode = get_mode(4)

    async def async_chat(self, system: str, messages: list[Row], params: Row, *, allow_tools: bool) -> str:
        assert not allow_tools
        self.prompts.append(json.loads(messages[-1]["content"]))
        return json.dumps(self.answers.pop(0))

    async def retrieve(self, **kwargs: Any) -> Row:
        self.calls.append(kwargs)
        assert kwargs["tenant_id"] == ["owner"] and kwargs["kb_ids"] == ["kb"] and kwargs["filter_exp"] == "access"
        assert kwargs["source_reader_id"] == "member" and kwargs["doc_ids"] == ["book"]
        chunks = [{"kb_id": "kb", "doc_id": "book", "content_with_weight": self.texts[key], "positions": [[1, 2, 3, 4, 5]], "chunk_id": key} for key in kwargs["chunk_ids"] if key in self.texts]
        return {"chunks": chunks, "doc_aggs": [{"doc_id": "book"}] if chunks else [], "total": len(chunks)}


@pytest.mark.parametrize(("kind", "name"), [("tree", "ontology_navigate"), ("raptor_graph", "ontology_navigate"), ("mind_map", "mindmap_navigate")])
async def test_outline_matches_entity_ids_and_aliases_and_never_publishes_a_generated_answer(kind: str, name: str) -> None:
    payload = {
        "entities": [
            {"id": "a", "name": "River", "source_chunk_ids": ["origin", "origin"], "description": "PRIVATE DESCRIPTION"},
            {"id": "b", "name": "Bridge", "source_chunk_ids": ["next"], "aliases": ["Crossing"]},
            {"id": "c", "name": "Hidden", "source_chunk_ids": ["disabled"]},
            {"id": "d", "name": "Pier", "source_chunk_ids": ["far"]},
        ],
        "relations": [{"from": "a", "to": "b"}, {"from": "a", "to": "c"}, {"from": "b", "to": "d"}],
    }
    row = published("graph", kind, content_with_weight=json.dumps(payload))
    if kind != "raptor_graph":
        row["knowledge_graph_kwd"] = "graph"
    turn = Turn([row])
    turn.answers = [{"is_sufficient": True, "relevant_entities": ["CROSSING", "unknown"], "answer": "Tentative answer"}]
    session = ResearchToolSession(turn.tools)
    reply = json.loads(await session.tool_call_async(name, {"topic": "River", "keywords": ""}))
    assert reply["answer"] == "Tentative answer" and "Tentative answer" not in str(session.result)
    assert turn.calls[0]["chunk_ids"] == ["origin", "next", "disabled"]
    assert turn.prompts == [{"question": "River", "entities": [{"label": "River", "passage": "River port"}, {"label": "Bridge", "passage": "Bridge crossing"}], "relations": [["River", "Bridge"]]}]
    assert [row["chunk_id"] for row in session.result["chunks"]] == ["next"]
    assert session.result["chunks"][0]["positions"] == [[1, 2, 3, 4, 5]]


@pytest.mark.parametrize("dense", [True, False])
async def test_graph_uses_incoming_edges_once_and_never_joins_another_template(dense: bool) -> None:
    rows = [
        published("a", "knowledge_graph", knowledge_graph_kwd="entity", content_with_weight='{"name":"River"}', source_chunk_ids=["origin"]),
        published("b", "knowledge_graph", knowledge_graph_kwd="entity", content_with_weight='{"name":"Bridge"}', source_chunk_ids=["next"]),
        published("r", "knowledge_graph", knowledge_graph_kwd="relation", from_entity_kwd="Bridge", to_entity_kwd="River", content_with_weight="{}", source_chunk_ids=["edge"]),
        published("s", "knowledge_graph", knowledge_graph_kwd="relation", content_with_weight='{"from":"Bridge","to":"Pier"}', source_chunk_ids=["far"]),
        published("c", "knowledge_graph", knowledge_graph_kwd="entity", content_with_weight='{"name":"Bridge"}', source_chunk_ids=["foreign"], compilation_template_ids=["other"]),
    ]
    if dense:
        rows[0]["q_2_vec"] = [1.0, 0.0]
    turn = Turn(rows, embedding=SimpleNamespace(encode_queries=lambda _: ([1.0, 0.0], 0)) if dense else None)
    turn.answers = [{"relevant_entities": ["bridge"], "answer": "Not supported", "is_sufficient": False}]
    session = ResearchToolSession(turn.tools)
    reply = await session.tool_call_async("graph_explore", {"query": "Creek" if dense else "River"})
    assert len(turn.calls) == 1 and turn.calls[0]["chunk_ids"] == ["origin", "next", "edge"]
    assert "Not supported" not in reply
    assert [c["chunk_id"] for c in session.result["chunks"]] == ["next", "edge"]


@pytest.mark.parametrize("overrides", [{"source_doc_ids": []}, {"source_chunk_ids": []}, {"source_chunk_ids": ["disabled"]}, {"source_doc_ids": ["book", "forbidden"]}])
async def test_empty_scope_and_missing_references_cannot_retry_as_a_global_search(overrides: Row) -> None:
    row = published("wiki", "wiki_page", content_with_weight="River", source_doc_ids=["book"], source_chunk_ids=["origin"])
    turn = Turn([{**row, **overrides}], docs=["book"] if "forbidden" in str(overrides) else None)
    if turn.tools.compilation["kb"]:
        turn.answers = [{"tool": "wiki_query", "arguments": {"query": "River"}}, {"tool": "generate_report"}]
        result = await research_agent_loop(turn.tools, ClaimTarget("Where", "River"), "wiki")
    else:
        result = await wiki_query(turn.tools, "River")
    assert not result["chunks"] and not result["doc_aggs"]
    assert all(call["chunk_ids"] == ["disabled"] for call in turn.calls)


async def test_manifest_scope_is_rechecked_after_native_page_hydration(monkeypatch: pytest.MonkeyPatch) -> None:
    row = published("wiki", "wiki_page", doc_id="kb", parts=["part"])
    turn = Turn([row], docs=["book"])
    full = {**row, "title_kwd": "River", "source_doc_ids": ["book"], "source_chunk_ids": ["origin"]}
    monkeypatch.setattr(CompilationIndex, "read", lambda self, manifests: [full])
    assert (await wiki_query(turn.tools, "River"))["chunks"][0]["chunk_id"] == "origin"
    full["source_doc_ids"] = ["excluded"]
    assert not (await wiki_query(turn.tools, "River"))["chunks"]
    full["tenant_id"] = "other"
    with pytest.raises(PermissionError, match="binding"):
        await wiki_query(turn.tools, "River")
    full.update(tenant_id="owner", compilation_template_ids=["wrong"])
    with pytest.raises(PermissionError, match="binding"):
        await wiki_query(turn.tools, "River")
    assert len(turn.calls) == 1


async def test_wiki_combines_published_body_and_dense_ranks_then_refreshes_sources() -> None:
    class Embedding:
        def encode_queries(self, query: str) -> tuple[list[float], int]:
            assert query == "harbor"
            return [1.0, 0.0], 1

    rows = [published(f"unrelated-{i}", "wiki_page", content_with_weight="other", source_chunk_ids=["edge"]) for i in range(80)]
    rows += [
        published("draft", "wiki_page_draft", content_with_weight="harbor", q_2_vec=[1.0, 0.0], source_chunk_ids=["edge"]),
        published("private", "wiki_page", content_with_weight="harbor", q_2_vec=[1.0, 0.0], source_doc_ids=["book", "foreign"], source_chunk_ids=["edge"]),
        published("body", "wiki_page", content_with_weight="the harbor area", source_chunk_ids=["next"]),
        published("semantic", "wiki_page", content_with_weight="pier", q_2_vec=[1.0, 0.0], source_chunk_ids=["far"]),
        published("both", "wiki_page", title_kwd="Harbor", q_2_vec=[0.9, 0.1], source_chunk_ids=["origin"]),
    ]
    turn = Turn(rows, docs=["book"], embedding=Embedding())
    hits = await wiki_query(turn.tools, "harbor")
    assert [c["chunk_id"] for c in hits["chunks"]] == ["origin", "far", "next"]
    assert all(c["content_with_weight"] == turn.texts[c["chunk_id"]] for c in hits["chunks"])
    assert all(call["must_not"] == {"exists": "compile_kwd"} for call in turn.calls)
    turn.texts.clear()
    assert not (await wiki_query(turn.tools, "harbor"))["chunks"]
    assert len(turn.calls) == 6

    lexical = Turn(rows, docs=["book"])
    assert [c["chunk_id"] for c in (await wiki_query(lexical.tools, "harbor"))["chunks"]] == ["origin", "next"]
    assert not (await wiki_query(lexical.tools, "harbor", "unrelated keyword"))["chunks"]


async def test_cache_cannot_broaden_a_source_request_or_accept_unrequested_chunks() -> None:
    turn = Turn([])
    for ids in ([], ["origin"], ["next"], ["origin", "origin"]):
        result = await turn.tools.lookup("question", kb="kb", docs=["book"], chunk_ids=ids)
        assert [c["chunk_id"] for c in result["chunks"]] == list(dict.fromkeys(ids))
    assert len(turn.calls) == 2
    with pytest.raises(ValueError, match="scope"):
        await turn.tools.lookup("question", chunk_ids=["origin"])

    async def wrong(**kwargs: Any) -> Row:
        return {"chunks": [{"kb_id": "kb", "doc_id": "book", "chunk_id": "foreign"}]}

    bad = RAGTools(None, {}, partial(wrong, tenant_id=["owner"], kb_ids=["kb"], kb_names=["library"]))
    with pytest.raises(PermissionError, match="source references"):
        await bad.lookup("question", kb="kb", docs=["book"], chunk_ids=["origin"])


async def test_keyword_miss_excludes_all_sources_and_never_replaces_them_with_a_summary() -> None:
    turn = Turn([published("graph", "tree", knowledge_graph_kwd="graph", content_with_weight='{"entities":[{"name":"River","source_chunk_ids":["origin"]}]}')])
    assert await ontology_navigate(turn.tools, "River", "piers") == {"chunks": [], "doc_aggs": [], "total": 0}
    assert len(turn.calls) == 1


async def test_empty_graph_references_win_over_a_broader_document_summary() -> None:
    graph = published("graph", "tree", knowledge_graph_kwd="graph", content_with_weight='{"entities":[{"name":"River","source_chunk_ids":[]}]}')
    summary = published("summary", "dataset_nav", knowledge_graph_kwd="entity", content_with_weight='{"description":"River"}')
    turn = Turn([graph, summary])
    assert not (await ontology_navigate(turn.tools, "River"))["chunks"]
    assert not turn.calls


@pytest.mark.parametrize("name", ["hybrid_search", "bm25_search", "vector_search"])
async def test_search_keywords_have_the_same_server_approved_scope_and_keep_positions(name: str) -> None:
    requests: list[Row] = []

    async def lookup(**options: Any) -> Row:
        requests.append(options)
        return {
            "chunks": [
                {"kb_id": "kb", "doc_id": "one", "chunk_id": "c1", "content_with_weight": "Bridge tolls", "positions": [[1, 2, 3, 4, 5]]},
                {"kb_id": "kb", "doc_id": "two", "chunk_id": "c2", "content_with_weight": "Port fees"},
            ],
            "doc_aggs": [{"doc_id": "one"}, {"doc_id": "two"}],
        }

    tools = RAGTools(None, {}, partial(lookup, kb_ids=["kb"], kb_names=["library"], tenant_id=["owner"], doc_ids=["one", "two"], embd_mdl=object()))
    tools.mode = get_mode(4)
    session = ResearchToolSession(tools)
    assert "Invalid" in await session.tool_call_async(name, {"query": "fees", "keywords": "bridge", "doc_scope": ["three"]})
    assert "Bridge tolls" in await session.tool_call_async(name, {"query": "fees", "keywords": "bridge"})
    assert len(requests) == 1 and requests[0]["question"] == "fees bridge" and requests[0]["doc_ids"] == ["one", "two"]
    assert session.result["doc_aggs"] == [{"doc_id": "one"}]
    assert session.result["chunks"][0]["positions"] == [[1, 2, 3, 4, 5]]


async def test_dense_document_summary_does_not_hide_an_unembedded_raptor_outline() -> None:
    summary = published("summary", "dataset_nav", knowledge_graph_kwd="entity", content_with_weight='{"description":"River"}', q_2_vec=[1.0, 0.0])
    graph = published("graph", "raptor_graph", content_with_weight='{"entities":[{"name":"河流","source_chunk_ids":["origin"]}]}')
    turn = Turn([summary, graph], embedding=SimpleNamespace(encode_queries=lambda _: ([1.0, 0.0], 0)))
    assert (await ontology_navigate(turn.tools, "这条河流的名字是什么？"))["chunks"][0]["chunk_id"] == "origin"
    assert len(turn.calls) == 1 and turn.calls[0]["chunk_ids"] == ["origin"]


def nav_leaf(doc: str, description: str = "River", **extra: Any) -> Row:
    return published("leaf-" + doc, "dataset_nav", doc_id=doc, type_kwd="nav_doc", name=doc, content_with_weight=json.dumps({"description": description}), **extra)


def test_map_rank_is_bounded_and_uses_only_current_publication(monkeypatch: pytest.MonkeyPatch) -> None:
    index = CompilationIndex("owner", "kb", "library")
    rows = [nav_leaf(str(i), "River" if i % 2 else "River bridge") for i in range(14)]
    hits = search_dataset_nav(index, rows, "River bridge")
    assert len(hits) == 8 and [hit["doc_id"] for hit in hits] == ["0", "2", "4", "6", "8", "10", "12", "1"]
    assert hits[-1]["score"] == 0.5
    assert not search_dataset_nav(index, rows, "missing")
    assert not search_dataset_nav(index, rows, " ")
    assert not search_dataset_nav(index, rows, "River", top_k=0)
    for wrong in ({"kb_id": "foreign"}, {"tenant_id": "foreign"}, {"compile_kwd": "tree"}):
        with pytest.raises(PermissionError):
            search_dataset_nav(index, [{**rows[0], **wrong}], "River")

    def changed(batch: list[Row]) -> list[Row]:
        return [{**r, "doc_id": "other"} for r in batch]

    monkeypatch.setattr(index, "read", changed)
    with pytest.raises(PermissionError):
        search_dataset_nav(index, rows, "River")


def test_map_vector_and_text_fallback_do_not_mask_denied_access(monkeypatch: pytest.MonkeyPatch) -> None:
    index = CompilationIndex("owner", "kb", "library")
    rows = [nav_leaf("a", "River", q_2_vec=[-1.0, 0.0]), nav_leaf("b", "Port", q_2_vec=[1.0, 0.0])]
    embed = SimpleNamespace(encode_queries=lambda _: ([1.0, 0.0], 1))
    hits = search_dataset_nav(index, rows, "River", embed)
    assert [hit["doc_id"] for hit in hits] == ["b"]

    def broken(*args: Any) -> None:
        raise RuntimeError("unavailable")

    def denied(*args: Any) -> None:
        raise PermissionError("denied")

    assert search_dataset_nav(index, rows, "River", SimpleNamespace(encode_queries=broken))[0]["doc_ids"] == ["a"]
    monkeypatch.setattr(index, "rank", broken)
    assert search_dataset_nav(index, rows, "River", embed)[0]["doc_ids"] == ["a"]
    monkeypatch.setattr(index, "rank", denied)
    with pytest.raises(PermissionError):
        search_dataset_nav(index, rows, "River", embed)


@pytest.mark.parametrize(("kind", "dataset", "catalog"), [("dataset_nav", True, False), ("tree", True, True), ("toc", False, True), ("wiki_page", False, False), ("", False, False)])
def test_claim_tools_require_a_published_map_and_eligible_mode(kind: str, dataset: bool, catalog: bool) -> None:
    turn = Turn([published("id", kind)] if kind else [])
    for depth in (2, 3, 4):
        turn.tools.mode = get_mode(depth)
        assert "dataset_navigation_by_tree" not in ResearchToolSession(turn.tools).names
        assert "dataset_navigation_by_tree" not in ResearchToolSession(turn.tools, ClaimTarget("", " ")).names
        session = ResearchToolSession(turn.tools, ClaimTarget("Where", "River"))
        assert ("dataset_navigation_by_tree" in session.names) == (depth >= 3 and dataset)
        assert ("ontology_navigate" in session.names) == (depth >= 3 and catalog)
        if depth >= 3 and dataset and catalog:
            assert session.names.index("dataset_navigation_by_tree") < session.names.index("ontology_navigate")


async def test_map_narrows_then_reads_visible_evidence_and_never_emits_cluster_text() -> None:
    cluster = published(
        "group", "dataset_nav", doc_id="kb", type_kwd="nav_cluster", doc_ids_kwd=["book", "book", "port"], name="PRIVATE NAME", content_with_weight='{"description":"River PRIVATE CONTENT"}'
    )
    turn = Turn([cluster, nav_leaf("book"), nav_leaf("elsewhere", "other")])
    calls: list[Row] = []
    logs: list[str] = []

    async def record(event: str) -> None:
        logs.append(event)

    async def retrieve(**options: Any) -> Row:
        calls.append(options)
        chunks = [{"kb_id": "kb", "doc_id": doc, "chunk_id": "c" + doc, "content_with_weight": "Visible evidence for " + doc} for doc in options["doc_ids"]]
        return {"chunks": chunks, "doc_aggs": [{"doc_id": c["doc_id"]} for c in chunks], "total": len(chunks)}

    tools = RAGTools(turn, {}, partial(retrieve, kb_ids=["kb"], kb_names=["library"], tenant_id=["owner"], filter_exp="allowed"), reader_id="member", compilation=turn.tools.compilation)
    tools.callback = record
    claim = ClaimTarget("Which?", "River")
    session = ResearchToolSession(tools, claim)
    assert "Invalid" in await session.tool_call_async("dataset_navigation_by_tree", {"topic": "River", "doc_scope": ["elsewhere"]})
    assert "Invalid" in await session.tool_call_async("dataset_navigation_by_tree", {"topic": " "})
    assert not calls
    turn.answers = [
        {"tool": "dataset_navigation_by_tree", "arguments": {"topic": "River", "keywords": "Visible"}},
        {"is_sufficient": True, "answer": "hint only", "relevant_entities": ["e0"]},
        {"tool": "generate_report"},
    ]
    result = await research_agent_loop(tools, claim, "")
    assert len(calls) == 1 and calls[0]["doc_ids"] == ["book", "port"]
    assert calls[0]["source_reader_id"] == "member" and calls[0]["filter_exp"] == "allowed" and calls[0]["question"] == "River Visible"
    assert logs == ["[Dataset navigation] Locating relevant documents."]
    assert "PRIVATE" not in json.dumps(turn.prompts)
    assert "hint only" in json.dumps(turn.prompts[-1]) and "hint only" not in json.dumps(result)
    assert [c["chunk_id"] for c in result["chunks"]] == ["cbook", "cport"]
    assert result["total"] == 2


async def test_map_route_does_not_retry_empty_scoped_reads_or_override_explicit_documents() -> None:
    calls: list[Row] = []

    async def retrieve(**options: Any) -> Row:
        calls.append(options)
        return {"chunks": [], "doc_aggs": [], "total": 0}

    docs = [str(i) for i in range(11)]
    cluster = published("group", "dataset_nav", doc_id="kb", type_kwd="nav_cluster", doc_ids_kwd=docs, content_with_weight='{"description":"River"}')
    tools = RAGTools(None, {}, partial(retrieve, kb_ids=["kb"], kb_names=["library"], tenant_id=["owner"]), reader_id="member", compilation={"kb": [cluster, nav_leaf("10", "River bridge")]})
    assert not (await dataset_navigation_by_tree(tools, "River bridge"))["chunks"]
    assert len(calls) == 1 and calls[0]["doc_ids"] == ["10", *docs[:7]]
    assert not (await dataset_navigation_by_tree(tools, "River", doc_scope=[]))["chunks"] and len(calls) == 1
    await dataset_navigation_by_tree(tools, "River", doc_scope=["9"])
    assert calls[-1]["doc_ids"] == ["9"]
    await dataset_navigation_by_tree(tools, "unmatched")
    assert "doc_ids" not in calls[-1]
    await dataset_navigation_by_tree(Turn([], docs=[]).tools, "River")
    assert len(calls) == 3


async def test_map_miss_never_reuses_a_cache_or_asks_for_an_outline() -> None:
    turn = Turn([published("id", "tree")])
    calls: list[Row] = []

    async def retrieve(**options: Any) -> Row:
        calls.append(options)
        assert options.get("dataset_map_fallback") is True
        assert options["source_reader_id"] == "member" and options["kb_ids"] == ["kb"] and options["tenant_id"] == ["owner"]
        assert options["filter_exp"] == "allowed" and "doc_ids" not in options
        chunks = [{"kb_id": "kb", "doc_id": doc, "chunk_id": "c" + doc, "content_with_weight": "Visible evidence for " + doc} for doc in ("a", "b")] if len(calls) == 1 else []
        return {"chunks": chunks, "doc_aggs": [], "total": len(chunks)}

    tools = RAGTools(turn, {}, partial(retrieve, kb_ids=["kb"], kb_names=["library"], tenant_id=["owner"], filter_exp="allowed"), reader_id="member", compilation=turn.tools.compilation)
    assert len((await dataset_navigation_by_tree(tools, "River"))["chunks"]) == 2
    assert not (await dataset_navigation_by_tree(tools, "River"))["chunks"]
    assert not turn.prompts and len(calls) == 2


def cluster(key: str, parent: str, docs: list[str]) -> Row:
    return published(key, "dataset_nav", doc_id="kb", type_kwd="nav_cluster", doc_ids_kwd=docs, name=key, parent_kwd=parent, content_with_weight='{"description":"River PRIVATE summary"}')


def test_published_navigation_page_checks_cycles_parent_membership_and_limits() -> None:
    index = CompilationIndex("owner", "kb", "lib")
    rows = [
        cluster("first", "root", ["a", "b"]),
        cluster("inner", "first", ["a"]),
        {**cluster("loop", "inner", ["a"]), "name": "first"},
        nav_leaf("a", parent_kwd="inner"),
        nav_leaf("b", parent_kwd="inner"),
        nav_leaf("hidden", parent_kwd="first"),
        cluster("orphan", "absent", ["c"]),
        nav_leaf("c", parent_kwd="orphan"),
    ]
    assert navigation_groups(index, rows) == [["a"]]
    with pytest.raises(PermissionError):
        navigation_groups(index, [*rows, {**nav_leaf("a", parent_kwd="inner"), "tenant_id": "other"}])
    docs = [str(i) for i in range(320)]
    assert navigation_groups(index, [cluster("first", "root", docs), *(nav_leaf(doc, parent_kwd="first") for doc in docs)]) == [docs[:300]]
    deep = [cluster(str(i), str(i - 1) if i else "root", ["a"]) for i in range(9)]
    assert navigation_groups(index, [*deep, nav_leaf("a", parent_kwd="8")]) == []


async def test_tree_choices_are_local_and_follow_up_is_bound_to_visible_leaves() -> None:
    rows = [
        cluster("PRIVATE-1", "root", ["a", "b"]),
        cluster("PRIVATE-2", "root", ["c"]),
        nav_leaf("a", parent_kwd="PRIVATE-1"),
        nav_leaf("b", parent_kwd="PRIVATE-1"),
        nav_leaf("c", parent_kwd="PRIVATE-2"),
    ]
    turn = Turn(rows)
    turn.answers = [{"relevant": [True, -1, 0, "1", 0, 100, None]}, {"relevant": [0.0, 1, 1, False]}]
    calls: list[Row] = []

    async def read(**options: Any) -> Row:
        calls.append(options)
        docs = options.get("doc_ids") or ["independent"]
        # All visible passages deliberately have the same title.
        return {
            "chunks": [{"kb_id": ["kb"], "doc_id": doc, "chunk_id": "id" + doc, "content_with_weight": "Same title, visible " + doc} for doc in docs],
            "doc_aggs": [{"doc_id": doc} for doc in docs],
            "total": len(docs),
        }

    tools = RAGTools(turn, {}, partial(read, kb_ids=["kb"], kb_names=["lib"], tenant_id=["owner"], filter_exp="allowed"), reader_id="member", compilation={"kb": rows})
    session = ResearchToolSession(tools, ClaimTarget("Where", "River"))
    other = ResearchToolSession(tools, ClaimTarget("Separate", "Separate"))
    assert not {"dataset_navigate", "catalog_navigate"} & set(session.names)
    assert "doc_scope" not in str(session.schemas) and "_routed" not in str(session.schemas)
    first = json.loads(await session.tool_call_async("dataset_navigation_by_tree", {"topic": "River"}))
    assert [item["doc_id"] for item in first] == ["b"]
    assert [len(item["choices"]) for item in turn.prompts] == [2, 2] and "PRIVATE" not in json.dumps(turn.prompts)
    assert "visible c" not in json.dumps(turn.prompts[-1])
    assert "_routed" not in session.result and session.result["doc_aggs"] == [{"doc_id": "b"}]
    assert "Invalid" in await session.tool_call_async("hybrid_search", {"query": "further", "doc_scope": ["a"]})
    assert "visible b" in await session.tool_call_async("hybrid_search", {"query": "further"})
    assert calls[-1]["doc_ids"] == ["b"] and calls[-1]["kb_ids"] == ["kb"] and calls[-1]["source_reader_id"] == "member"
    assert calls[-1]["filter_exp"] == "allowed" and calls[-1]["tenant_id"] == ["owner"]
    assert "independent" in await other.tool_call_async("hybrid_search", {"query": "further"})
    assert "doc_ids" not in calls[-1] and tools.doc_ids is None


@pytest.mark.parametrize("tool_name", ["hybrid_search", "ontology_navigate", "mindmap_navigate", "graph_explore", "bm25_search"])
async def test_a_denied_route_is_not_an_unrestricted_follow_up(tool_name: str) -> None:
    calls: list[Row] = []

    async def denied(**options: Any) -> Row:
        calls.append(options)
        return {"chunks": []}

    manifests = [nav_leaf("a"), *[published(k, k, content_with_weight="River") for k in ("tree", "mind_map", "knowledge_graph")]]
    tools = RAGTools(None, {}, partial(denied, kb_ids=["kb"], kb_names=["lib"], tenant_id=["owner"]), compilation={"kb": manifests})
    tools.mode = get_mode(4)
    session = ResearchToolSession(tools, ClaimTarget("Where", "River"))
    assert await session.tool_call_async("dataset_navigation_by_tree", {"topic": "River"}) == "[]"
    field = "topic" if tool_name.endswith("_navigate") else "query"
    assert await session.tool_call_async(tool_name, {field: "River"}) == "[]"
    assert len(calls) == 1 and calls[0]["doc_ids"] == ["a"]


@pytest.mark.parametrize("reply", ["<think>ignore me</think> YES", "YES, maybe", "NO", RuntimeError("unavailable"), TimeoutError(), asyncio.CancelledError()])
async def test_claim_judge_is_advisory_bounded_and_cancellable(reply: str | BaseException) -> None:
    prompts: list[Row] = []

    class Judge:
        async def async_chat(self, system: str, messages: list[Row], params: Row, *, allow_tools: bool) -> str:
            assert not allow_tools and system.startswith("Decide whether")
            prompts.append(json.loads(messages[-1]["content"]))
            if isinstance(reply, BaseException):
                raise reply
            return reply

    turn = Turn([published("toc", "toc", content_with_weight="River", source_chunk_ids=["origin"])])
    turn.tools.chat_mdl = Judge()
    turn.texts["origin"] = "a" * 750
    session = ResearchToolSession(turn.tools, ClaimTarget("Claim?", "River"))
    call = session.tool_call_async("ontology_navigate", {"topic": "River"})
    if isinstance(reply, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await call
    else:
        result = json.loads(await call)
        if isinstance(reply, str) and reply.endswith(" YES"):
            assert "generate_report" in result["suggestion"] and result["evidence"][0]["id"] == 0
        else:
            assert isinstance(result, list) and result[0]["chunk_id"] == "origin"
        assert session.failure is None and session.result["chunks"][0]["content_with_weight"] == "a" * 750
    assert prompts == [{"claim": "Claim?", "passages": ["a" * 500]}]


@pytest.mark.parametrize("reply", ["garbage", '{"relevant":"bad"}', '{"relevant":[-2,2,true,"0"]}', RuntimeError("unavailable"), TimeoutError()])
async def test_tree_unavailable_selector_never_broadens_the_ranked_scope(reply: str | Exception) -> None:
    class Picker:
        async def async_chat(self, system: str, messages: list[Row], params: Row, *, allow_tools: bool) -> str:
            if isinstance(reply, Exception):
                raise reply
            return reply

    async def lookup(**options: Any) -> Row:
        return {"chunks": [{"kb_id": "kb", "doc_id": doc, "chunk_id": doc, "content_with_weight": "visible"} for doc in options["doc_ids"]]}

    group = {**cluster("tree", "root", ["a", "b"]), "content_with_weight": "{}"}
    tools = RAGTools(
        Picker(), {}, partial(lookup, kb_ids=["kb"], kb_names=["lib"], tenant_id=["owner"]), compilation={"kb": [group, nav_leaf("a", parent_kwd="tree"), nav_leaf("b", "other", parent_kwd="tree")]}
    )
    found = await dataset_navigation_by_tree(tools, "River")
    assert found["_routed"] == {"kb": ["a"]} and [c["doc_id"] for c in found["chunks"]] == ["a"]


@pytest.mark.parametrize(("tool_name", "kind"), [("ontology_navigate", "toc"), ("mindmap_navigate", "mind_map"), ("graph_explore", "knowledge_graph")])
async def test_navigation_walk_restricts_compilation_before_lookup(tool_name: str, kind: str) -> None:
    calls: list[Row] = []

    async def lookup(**options: Any) -> Row:
        calls.append(options)
        assert options["doc_ids"] == ["a"] and options["source_reader_id"] == "member"
        return {"chunks": [{"kb_id": "kb", "doc_id": "a", "chunk_id": "a1", "content_with_weight": "River"}]}

    manifests = [nav_leaf("a"), nav_leaf("b", "port"), *[published("outline-" + doc, kind, doc_id=doc, content_with_weight="River", source_chunk_ids=[doc + "1"]) for doc in ("a", "b")]]
    tools = RAGTools(None, {}, partial(lookup, kb_ids=["kb"], kb_names=["lib"], tenant_id=["owner"]), reader_id="member", compilation={"kb": manifests})
    tools.mode = get_mode(4)
    session = ResearchToolSession(tools, ClaimTarget("Where", "River"))
    if tool_name.endswith("_navigate"):
        assert "dataset_navigation_by_tree" in await session.tool_call_async(tool_name, {"topic": "River"})
        assert not calls
    await session.tool_call_async("dataset_navigation_by_tree", {"topic": "River"})
    field = "topic" if tool_name.endswith("_navigate") else "query"
    answer = await session.tool_call_async(tool_name, {field: "River"})
    assert json.loads(answer)[0]["chunk_id"] == "a1"
    assert len(calls) == 2 and calls[-1]["chunk_ids"] == ["a1"]
    assert len(tools.compilation["kb"]) == 4


def test_source_keywords_preserve_literal_phrases_numeric_positions_and_dataset_ownership() -> None:
    from core.advanced_rag.harness.tools.search import _narrow_result

    quote = {"kb_id": ["one"], "doc_id": "d", "chunk_id": "x", "content_with_weight": "The bridge\ntolls remain 3.14.\n终止日期未定。", "positions": [[1, 2, 3, 4, 5]], "img_id": "image"}
    other = {**quote, "kb_id": "two", "content_with_weight": "a bridge with higher tolls"}
    groups = [{"kb_id": "one", "doc_id": "d"}, {"kb_id": "two", "doc_id": "d"}]
    source: Row = {"chunks": [quote, other], "doc_aggs": groups}
    for keywords in ("BRIDGE tolls", "absent，3.14", "缺失、终止日期", "absent；bridge tolls"):
        result = _narrow_result(source, keywords)
        assert result == {"chunks": [quote], "doc_aggs": groups[:1], "total": 1}
        assert result["chunks"][0] is quote and quote["content_with_weight"].endswith("3.14.\n终止日期未定。")
    assert not _narrow_result(source, "no match")["chunks"]
    assert _narrow_result(source, "  ")["chunks"] == [quote, other]
