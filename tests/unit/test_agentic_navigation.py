"""Published topology narrows evidence; it never grants access to new documents."""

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
from core.advanced_rag.harness.tools.navigation import catalog_navigate
from core.advanced_rag.harness.types import ClaimTarget, Row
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


@pytest.mark.parametrize(("kind", "name"), [("tree", "catalog_navigate"), ("raptor_graph", "catalog_navigate"), ("mind_map", "mindmap_navigate")])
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
    row = published("wiki", "artifact_page", content_with_weight="River", source_doc_ids=["book"], source_chunk_ids=["origin"])
    turn = Turn([{**row, **overrides}], docs=["book"] if "forbidden" in str(overrides) else None)
    if turn.tools.compilation["kb"]:
        turn.answers = [{"tool": "wiki_query", "arguments": {"query": "River"}}, {"tool": "generate_report"}]
        result = await research_agent_loop(turn.tools, ClaimTarget("Where", "River"), "wiki")
    else:
        result = await wiki_query(turn.tools, "River")
    assert not result["chunks"] and not result["doc_aggs"]
    assert all(call["chunk_ids"] == ["disabled"] for call in turn.calls)


async def test_manifest_scope_is_rechecked_after_native_page_hydration(monkeypatch: pytest.MonkeyPatch) -> None:
    row = published("wiki", "artifact_page", doc_id="kb", parts=["part"])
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
    assert await catalog_navigate(turn.tools, "River", "piers") == {"chunks": [], "doc_aggs": [], "total": 0}
    assert len(turn.calls) == 1


async def test_empty_graph_references_win_over_a_broader_document_summary() -> None:
    graph = published("graph", "tree", knowledge_graph_kwd="graph", content_with_weight='{"entities":[{"name":"River","source_chunk_ids":[]}]}')
    summary = published("summary", "dataset_nav", knowledge_graph_kwd="entity", content_with_weight='{"description":"River"}')
    turn = Turn([graph, summary])
    assert not (await catalog_navigate(turn.tools, "River"))["chunks"]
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
    assert (await catalog_navigate(turn.tools, "这条河流的名字是什么？"))["chunks"][0]["chunk_id"] == "origin"
    assert len(turn.calls) == 1 and turn.calls[0]["chunk_ids"] == ["origin"]
