"""Chat HTTP through the registered model driver, real SQL and retrieval ranking."""

import asyncio
import json
from functools import partial
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import numpy as np
import pytest
import requests
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from api.db import db_models
from api.db.db_models import CompilationRow, Conversation, Dialog, Document, Knowledgebase, TenantModel, TenantModelInstance, TenantModelProvider, UserTenant
from api.db.services import tenant_llm_service
from api.db.services.dialog_service import _research_sources, _research_tools
from api.db.services.raptor_graph_service import build_raptor_graph
from common import settings
from core.advanced_rag import RAGTools
from core.advanced_rag.harness.agent import ResearchToolSession
from core.advanced_rag.harness.tools.navigation import dataset_navigation_by_tree, ontology_navigate
from core.advanced_rag.harness.types import ClaimTarget
from core.advanced_rag.knowlege_compile.dataset_nav import _make_nav_cluster_row, _make_nav_doc_row, search_dataset_nav
from core.nlp.search import Dealer
from core.utils.compilation_index import CompilationIndex
from tests.support.dataset_search_http import search_api as search_api
from tests.support.openai_http import intercept_chat
from tests.support.registered_model import register_model
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api


def test_research_chat_recalls_published_sources_and_commits_only_final_answers(runtime_upload_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = runtime_upload_api
    engine = env["engine"]
    owner, foreign = env["owners"]
    dataset, doc, chat, page, first, second, third = (uuid4().hex for _ in range(7))
    env["journal"].event("reserve-agentic-search", dataset=dataset, document=doc, chat=chat, page=page, sessions=[first, second, third])
    async_engine = create_async_engine(engine.url, poolclass=NullPool)
    sessions = async_sessionmaker(async_engine, expire_on_commit=False)
    monkeypatch.setattr(db_models, "async_session_factory", sessions)
    monkeypatch.setattr(tenant_llm_service, "async_session_factory", sessions)
    calls: list[dict[str, Any]] = []
    requests_seen: list[dict[str, Any]] = []
    broken = False
    source = "The blue channel has 19 entries."
    answer = "There are 19 entries [ID:0]."

    async def candidates(req: dict[str, Any], indices: list[str], kb_ids: list[str], model: Any, **kwargs: Any) -> Dealer.SearchResult:
        assert kb_ids == [dataset] and req["dataset_indices"] == [(indices[0], dataset)] and len(indices) == 1
        assert req["topk"] == 123 and req["similarity"] == 0.4 and req["search_mode"] == {"sparse": {}}
        assert req["doc_ids"] in (None, [doc])
        assert req["available_int"] == 1 and req.get("id") == (["retained"] if req["doc_ids"] else None)
        requests_seen.append(dict(req))
        if broken:
            raise RuntimeError("Controlled retrieval unavailable")
        chunk = {"kb_id": dataset, "doc_id": doc, "available_int": 1, "docnm_kwd": "channel.md", "content_with_weight": source, "content_ltks": "blue channel", "_score": 0.95}
        return Dealer.SearchResult(total=2, ids=["retained", "gone"], field={"retained": chunk, "gone": {**chunk, "doc_id": "deleted", "content_with_weight": "RETIRED DOCUMENT"}}, query_vector=[])

    dealer = Dealer.__new__(Dealer)
    dealer.dataStore = SimpleNamespace(db_type=lambda: "infinity")
    monkeypatch.setattr(dealer, "search", candidates)
    monkeypatch.setitem(vars(settings), "retriever", dealer)
    monkeypatch.setitem(vars(settings), "docStoreConn", dealer.dataStore)

    def provider(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "fixture.invalid" and request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        assert "RETIRED DOCUMENT" not in str(body)
        calls.append(body)
        prompt = body["messages"][0]["content"]
        message: dict[str, Any] = {"role": "assistant"}
        response = {"id": "controlled", "created": 1, "model": "research-fixture", "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10}}
        if "Classify this retrieval" in prompt:
            message["content"] = '{"question_type":"comparative","requires_decomposition":true,"suggests_compilation":"wiki"}'
        elif "Plan evidence" in prompt:
            message["content"] = '{"claims":[{"question":"How many entries?","query":"channel"}]}'
        elif "Check whether" in prompt:
            message["content"] = '{"supported":[0],"evidence":[0],"missing":[]}'
        elif "Collect sources" in prompt:
            if any(m["role"] == "tool" for m in body["messages"]):
                message["content"] = "Finished source check"
            else:
                assert "wiki_query" in {tool["function"]["name"] for tool in body["tools"]}
                message["tool_calls"] = [{"id": "native", "type": "function", "function": {"name": "wiki_query", "arguments": '{"query":"channel"}'}}]
                message["content"] = ""
        else:
            assert "Configured voice" in prompt and source in prompt and "tools" not in body
            message["content"] = answer
            if body.get("stream"):
                chunk = {**response, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": message, "finish_reason": "stop"}]}
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")
        choice = {"index": 0, "message": message, "finish_reason": "tool_calls" if message.get("tool_calls") else "stop"}
        return httpx.Response(200, json={**response, "object": "chat.completion", "choices": [choice]})

    intercept_chat(monkeypatch, provider)
    headers = {"Authorization": f"Bearer {env['jwt']}"}

    def complete(identifier: str, depth: int, streaming: bool) -> requests.Response:
        data = {"chat_id": chat, "session_id": identifier, "messages": [{"role": "user", "content": "Compare channel counts."}], "stream": streaming, "reasoning": depth}
        return requests.post(env["base"] + "/api/v1/chat/completions", json=data, headers=headers, timeout=25)

    def stream(identifier: str, depth: int) -> list[dict[str, Any]]:
        response = complete(identifier, depth, True)
        assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
        return [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]

    try:
        with Session(engine) as writer:
            model = register_model(
                writer, tenant_id=owner, provider_name="OpenAI-API-Compatible", model_name="research-fixture", api_key="controlled", base_url="http://fixture.invalid/v1", is_tools=True
            )
            model_id = model.id
            writer.add(Knowledgebase(id=dataset, created_by=owner, name="Source library", tenant_id=owner, embd_id="", chunk_num=1, parser_config={}))
            writer.add(Document(id=doc, kb_id=dataset, created_by=owner, name="channel.md", parser_id="naive", type="doc", run="3"))
            writer.flush()
            entry = {"id": page, "kb_id": dataset, "compile_kwd": "wiki_page", "source_doc_ids": [doc], "source_chunk_ids": ["retained"], "content_with_weight": "Compiled channel index"}
            writer.add(CompilationRow(tenant_id=owner, kb_id=dataset, id=page, domain="wiki", doc_id=dataset, kind="wiki_page", payload=entry))
            config = {"system": "Configured voice {knowledge}", "parameters": [{"key": "knowledge"}], "quote": True, "reasoning": 3}
            writer.add(Dialog(id=chat, tenant_id=owner, name="Research", llm_id=model_id, tenant_llm_id=model_id, kb_ids=[dataset], prompt_config=config, top_k=123, similarity_threshold=0.4))
            writer.add_all(Conversation(id=key, dialog_id=chat, user_id=owner, name="Research scratch", message=[], reference=[]) for key in (first, second, third))
            writer.commit()

        frames = stream(first, 4)
        assert all(event["code"] == 0 for event in frames), frames[-1]
        assert frames[-1]["data"] is True and frames[-2]["data"]["final"]
        assert frames[0]["data"]["answer"] == "<retrieving>" and any(event["data"].get("answer") == "</retrieving>" for event in frames[:-1])
        progress = [event["data"]["answer"] for event in frames[:-1]]
        progress = progress[: progress.index("</retrieving>") + 1]
        assert progress == [
            "<retrieving>",
            "[Agentic RAG] Searching sources.<br/>",
            "[Formalizing the question] Choosing a search strategy.<br/>",
            "[Preliminary search] Looking for initial evidence.<br/>",
            "[Planner] Planning follow-up searches.<br/>",
            "[Orchestrator] Checking 1 search target (round 1).<br/>",
            "[Wiki lookup] Checking the compiled wiki.<br/>",
            "[Agentic research] Checking sources and coverage.<br/>",
            "[Composing the answer] Preparing an answer from the sources.<br/>",
            "</retrieving>",
        ]
        assert all(word not in "".join(progress) for word in (dataset, doc, source, "channel", "Finished source check", "wiki_query", "<think>"))
        assert [req["doc_ids"] for req in requests_seen] == [None, [doc]]
        assert any(any(m["role"] == "tool" and source in str(m["content"]) for m in body["messages"]) for body in calls)
        assert sum(bool(body.get("stream")) for body in calls) == 1
        response = complete(second, 2, False).json()
        assert response["code"] == 0 and response["data"]["answer"] == answer
        assert [req["question"] for req in requests_seen[-2:]] == ["Compare channel counts.", "channel"]
        assert all(not b.get("tools") for b in calls[-4:])

        broken = True
        failed = stream(third, 1)
        assert failed[-1]["code"] != 0 and all(frame["data"] is not True for frame in failed)
        assert failed[-1]["message"] == "Research request failed." and "Controlled retrieval unavailable" not in str(failed)
        assert "[Direct search]" in str(failed) and "[Composing the answer]" not in str(failed)
        attempted = len(requests_seen), len(calls)
        with Session(engine) as reader:
            for key in (first, second):
                saved = reader.get(Conversation, key)
                assert saved is not None and saved.message[-1]["content"].endswith(answer)
                assert ("<retrieving>" in saved.message[-1]["content"]) == (key == first)
                chunks = saved.reference[-1]["chunks"]
                assert len(chunks) == 1 and chunks[0]["document_id"] == doc and "vector" not in chunks[0]
            assert reader.get(Conversation, third).message == [] and reader.get(Conversation, third).reference == []
            assert reader.get(Dialog, chat).prompt_config["reasoning"] == 3
            assert reader.get(TenantModel, model_id).used_tokens > 0
        history = requests.get(f"{env['base']}/api/v1/chats/{chat}/sessions/{first}", headers=headers, timeout=10).json()["data"]
        assert history["messages"][-1]["content"] == "".join(progress) + answer
        assert history["reference"][-1]["chunks"][0]["document_id"] == doc
        # Exercise the same public progress contract in consumer replays without
        # storing request headers, model prompts or tool arguments.
        env["journal"].event("research-public-trace", progress=progress, answer=answer, history=history["messages"][-1]["content"])
        with Session(engine) as writer:
            writer.execute(sa.update(Knowledgebase).where(Knowledgebase.id == dataset).values(tenant_id=foreign, created_by=foreign))
            writer.commit()
        assert complete(third, 4, False).json()["code"] != 0
        assert (len(requests_seen), len(calls)) == attempted
        with Session(engine) as reader:
            assert reader.get(Conversation, third).message == []
            assert reader.get(CompilationRow, (owner, dataset, page)).payload == entry
    finally:
        asyncio.run(async_engine.dispose())
        with Session(engine) as writer:
            writer.execute(sa.delete(Conversation).where(Conversation.dialog_id == chat))
            writer.execute(sa.delete(Dialog).where(Dialog.id == chat))
            writer.execute(sa.delete(CompilationRow).where(CompilationRow.kb_id == dataset))
            writer.execute(sa.delete(Document).where(Document.id == doc))
            writer.execute(sa.delete(Knowledgebase).where(Knowledgebase.id == dataset))
            tenant_llm_service.TenantLLMService.delete_by_tenant_id(writer, owner)
            writer.commit()
        with Session(engine) as reader:
            assert all(reader.get(Conversation, key) is None for key in (first, second, third))
            assert reader.get(Document, doc) is None and reader.get(Knowledgebase, dataset) is None and reader.get(Dialog, chat) is None
            assert reader.get(CompilationRow, (owner, dataset, page)) is None
            assert not reader.scalar(sa.select(TenantModelProvider.id).where(TenantModelProvider.tenant_id == owner))
            assert not reader.scalar(sa.select(TenantModelInstance.id).where(TenantModelInstance.base_url == "http://fixture.invalid/v1"))
            assert not reader.scalar(sa.select(TenantModel.id).where(TenantModel.model_name == "research-fixture"))
            env["journal"].event("cleanup-agentic-search", sql_absent=True)


def test_ordinary_search_excludes_even_enabled_compiler_rows_before_ranking(search_api: dict[str, Any]) -> None:
    env = search_api
    owner, dataset, reader = env["owners"][0], env["dataset"], env["reader"]
    name, collection = "search_" + dataset, env["collections"]["dataset"]
    dealer = Dealer(settings.docStoreConn)
    source = env["rows"]["dataset"][1]

    class Embedding:
        def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
            return np.array([0.2] * 768), 1

    def recall(query: str, mode: str | None) -> set[str]:
        lookup = partial(
            dealer.retrieval,
            tenant_id=[owner],
            kb_ids=[dataset],
            kb_names=[name],
            doc_ids=[source["doc_id"]],
            filter_exp="",
            embd_mdl=Embedding(),
            page=1,
            page_size=8,
            similarity_threshold=0.0,
            search_mode={"hybrid": {}},
        )
        result = asyncio.run(RAGTools(None, {}, lookup, reader_id=owner).lookup(query, mode=mode))
        return {c["chunk_id"] for c in result["chunks"]}

    # No compiler column before the first publication.
    assert recall("availability dataset regression", "sparse") == {source["id"]}
    index = CompilationIndex(owner, dataset, name)
    index._schema()
    versions = [{**source, "id": uuid4().hex, "compile_kwd": kind} for kind in ("wiki_page", "wiki_page_draft", "tree")]
    env["journal"].event("reserve-compiled-rows", collection=collection, ids=[row["id"] for row in versions])
    assert settings.docStoreConn.insert(versions, collection, dataset) == []
    reader.flush(collection, timeout=60)
    assert len(reader.query(collection, filter="compile_kwd is not null", output_fields=["id"], consistency_level="Strong")) == len(versions)
    for mode in ("dense", "sparse", None):
        assert recall("availability dataset regression", mode) == {source["id"]}


def test_compiled_refs_recheck_shared_scope_and_load_exact_visible_passages(search_api: dict[str, Any]) -> None:
    """Published native graphs, independent SQL authorization, real Milvus filters."""
    env = search_api
    reader, teammate = env["owners"]
    membership = uuid4().hex
    keys = ["dataset", "foreign"]
    datasets = [env[key] for key in keys]
    names = ["search_" + dataset for dataset in datasets]
    owners = [reader, teammate]
    indices = [CompilationIndex(owner, dataset, name) for owner, dataset, name in zip(owners, datasets, names, strict=True)]
    publications: list[tuple[CompilationIndex, list[dict[str, Any]]]] = []
    dialog = SimpleNamespace(kb_ids=datasets, tenant_id=reader)
    env["journal"].event("reserve-source-graphs", datasets=datasets, membership=membership)
    try:
        with Session(env["engine"]) as db:
            db.add(UserTenant(id=membership, user_id=reader, tenant_id=teammate, role="normal", invited_by=teammate))
            db.commit()
            with pytest.raises(PermissionError, match="unavailable"):
                _research_sources(db, dialog, 4)
            db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == env["foreign"]).values(permission="team"))
            for index, key in zip(indices, keys, strict=True):
                origin = env["rows"][key]
                ids = [row["id"] for row in origin] + [env["rows"]["second"][1]["id"]]
                graph = build_raptor_graph([{"content_with_weight": "Currency", "raptor_layer_int": 1, "source_chunk_ids": ids}])
                entry = {
                    "id": uuid4().hex,
                    "kb_id": env[key],
                    "doc_id": origin[0]["doc_id"],
                    "compile_kwd": "raptor_graph",
                    "compilation_template_kind_kwd": "raptor",
                    "content_with_weight": json.dumps(graph),
                    "available_int": 0,
                }
                manifests = index.write([entry])
                publications.append((index, manifests))
                db.add(CompilationRow(tenant_id=index.tenant_id, kb_id=index.kb_id, doc_id=entry["doc_id"], id=entry["id"], kind="raptor_graph", domain="raptor", payload=manifests[0]))
            db.commit()
            snapshot = _research_sources(db, dialog, 4)
            assert all(not rows for _, rows in _research_sources(db, dialog, 2).values())
        assert all(len(rows) == 1 and rows[0]["parts"] and "content_with_weight" not in rows[0] for _, rows in snapshot.values())
        dealer = Dealer(settings.docStoreConn)

        def recall(docs: list[str] | None = None, expression: str = "") -> set[str]:
            lookup = partial(dealer.retrieval, tenant_id=owners, kb_ids=datasets, kb_names=names, doc_ids=docs, filter_exp=expression, embd_mdl=None, page=1, page_size=8)
            tools = RAGTools(None, {}, lookup, reader_id=reader, compilation={kb: rows for kb, (_, rows) in snapshot.items()})
            result = asyncio.run(ontology_navigate(tools, "Currency"))
            assert all(c["content_with_weight"] == "availability dataset regression" for c in result["chunks"])
            return {c["chunk_id"] for c in result["chunks"]}

        own, shared = (env["rows"][key][1]["id"] for key in keys)
        with Session(env["engine"]) as db:
            for index, key in zip(indices, keys, strict=True):
                source = env["rows"][key][0]["doc_id"]
                vector = [0.2] * 768
                records = [
                    _make_nav_doc_row(env[key], source, "Availability for this dataset", "cluster", 1, vector),
                    _make_nav_cluster_row(env[key], "cluster", "Availability of documents", "root", 0, [source], vector),
                    _make_nav_cluster_row(env[key], "invalid", "Availability of foreign documents", "root", 0, [source, env["doc"] if key == "foreign" else env["foreign_doc"]], vector),
                ]
                manifests = index.write(records)
                publications.append((index, manifests))
                for manifest in manifests:
                    db.add(CompilationRow(tenant_id=index.tenant_id, kb_id=index.kb_id, doc_id=manifest["doc_id"], id=manifest["id"], kind="dataset_nav", domain="structure", payload=manifest))
            db.commit()
            nav_snapshot = _research_sources(db, dialog, 3)
            assert all(not rows for _, rows in _research_sources(db, dialog, 2).values())

        class Embedding:
            def encode_queries(self, text: str) -> tuple[np.ndarray, int]:
                return np.array([0.2] * 768), 1

        for index in indices:
            published = [row for row in nav_snapshot[index.kb_id][1] if row["compile_kwd"] == "dataset_nav"]
            assert len(published) == 2
            assert {row["type_kwd"] for row in published} == {"nav_doc", "nav_cluster"}
            # There is no lexical overlap with the query. Both native KNN
            # hits must resolve to a published leaf and its in-scope cluster.
            hits = search_dataset_nav(index, published, "unrelated", Embedding())
            assert len(hits) == 2 and all(hit["score"] > 0.99 for hit in hits)
            assert hits[0]["doc_ids"] == hits[1]["doc_ids"]

        def route(docs: list[str] | None = None, expression: str = "") -> set[str]:
            lookup = partial(
                dealer.retrieval, tenant_id=owners, kb_ids=datasets, kb_names=names, doc_ids=docs, filter_exp=expression, embd_mdl=Embedding(), page=1, page_size=8, similarity_threshold=0.0
            )
            tools = RAGTools(None, {}, lookup, reader_id=reader, compilation={kb: rows for kb, (_, rows) in nav_snapshot.items()})
            result = asyncio.run(dataset_navigation_by_tree(tools, "availability dataset regression"))
            assert all(c["content_with_weight"] == "availability dataset regression" for c in result["chunks"])
            return {c["chunk_id"] for c in result["chunks"]}

        # "regression" appears only in source text, so a lexical map scan
        # must fall back to hybrid retrieval using the original snapshot.
        chat = SimpleNamespace(tenant_id=reader, prompt_config={}, top_n=8, similarity_threshold=0.0, vector_similarity_weight=0.0)
        kbs = [SimpleNamespace(id=kb, tenant_id=tenant, name=name) for kb, tenant, name in zip(datasets, owners, names, strict=True)]
        tools = _research_tools(chat, [], None, dealer, kbs, None, None, {}, "", None, None, nav_snapshot, False)

        def fallback() -> set[str]:
            result = asyncio.run(dataset_navigation_by_tree(tools, "regression"))
            return {c["chunk_id"] for c in result["chunks"]}

        class Picker:
            async def async_chat(self, system: str, messages: list[dict[str, Any]], params: dict[str, Any], *, allow_tools: bool) -> str:
                assert not allow_tools and system.startswith("Select relevant")
                choices = json.loads(messages[0]["content"])["choices"]
                assert choices == [{"index": i, "excerpt": "availability dataset regression"} for i in range(2)]
                return '{"relevant":[0,1]}'

        routed_tools = RAGTools(
            Picker(),
            {},
            partial(dealer.retrieval, tenant_id=owners, kb_ids=datasets, kb_names=names, filter_exp="", embd_mdl=Embedding(), page=1, page_size=8, similarity_threshold=0.0),
            reader_id=reader,
            compilation={kb: rows for kb, (_, rows) in nav_snapshot.items()},
        )
        claim = ResearchToolSession(routed_tools, ClaimTarget("availability", "availability dataset regression"))
        first = asyncio.run(claim.tool_call_async("dataset_navigation_by_tree", {"topic": "availability dataset regression"}))
        assert {row["chunk_id"] for row in json.loads(first)} == {own, shared}
        assert fallback() == {own, shared}
        assert route() == {own, shared}
        assert route([env["foreign_doc"]]) == {shared}
        assert route([]) == set()
        assert route(expression="content_with_weight LIKE '%no_match%'") == set()
        assert recall() == {own, shared}
        assert recall([env["foreign_doc"]]) == {shared}
        assert recall([]) == set()
        assert recall([env["second_doc"]]) == set()
        assert recall(expression="content_with_weight LIKE '%no_match%'") == set()
        with Session(env["engine"]) as db:
            db.execute(sa.update(UserTenant).where(UserTenant.id == membership).values(status="0"))
            db.commit()
        follow_up = asyncio.run(claim.tool_call_async("hybrid_search", {"query": "availability dataset regression"}))
        assert {row["chunk_id"] for row in json.loads(follow_up)} == {own}
        assert recall() == {own}
        assert route() == {own}
        assert fallback() == {own}
        with Session(env["engine"]) as db:
            db.execute(sa.update(Document).where(Document.id == env["doc"]).values(status="0"))
            db.commit()
        assert recall() == set()
        assert route() == set()
        assert fallback() == set()
        assert all(
            {
                r["available_int"]
                for r in env["reader"].query(index.collection, filter="pk in " + json.dumps([r["id"] for r in env["rows"][key]]), output_fields=["available_int"], consistency_level="Strong")
            }
            == {0, 1}
            for index, key in zip(indices, keys, strict=True)
        )
        env["journal"].event("verified-source-graphs", shared=True, disabled_excluded=True, revoked_excluded=True, empty_preserved=True)
    finally:
        with Session(env["engine"]) as db:
            db.execute(sa.delete(CompilationRow).where(CompilationRow.kb_id.in_(datasets)))
            db.execute(sa.delete(UserTenant).where(UserTenant.id == membership))
            db.commit()
        for index, manifests in publications:
            index.remove(manifests)
            assert not env["reader"].query(
                index.collection, filter="pk in " + json.dumps([part for manifest in manifests for part in manifest["parts"]]), output_fields=["pk"], consistency_level="Strong"
            )
        with Session(env["engine"]) as db:
            assert not db.scalar(sa.select(CompilationRow.id).where(CompilationRow.kb_id.in_(datasets)))
            assert db.get(UserTenant, membership) is None
        env["journal"].event("cleanup-source-graphs", sql_absent=True, physical_absent=True)


def test_direct_expansion_uses_published_wiki_passages_and_same_native_filter(search_api: dict[str, Any]) -> None:
    from core.advanced_rag.harness.orchestrator.direct import direct_search

    env = search_api
    dataset, owner, source = env["dataset"], env["owners"][0], env["doc"]
    kb = SimpleNamespace(id=dataset, tenant_id=owner, name="search_" + dataset)
    chat = SimpleNamespace(tenant_id=owner, prompt_config={}, top_n=8, similarity_threshold=0.0, vector_similarity_weight=0.0, kb_ids=[dataset])
    index = CompilationIndex(owner, dataset, kb.name)
    disabled, base = env["rows"]["dataset"]
    added = {**base, "id": uuid4().hex, "content_with_weight": "Planet orbital period", "content_ltks": "planet orbital period"}
    env["journal"].event("reserve-direct-expansion", dataset=dataset, source=source, passage=added["id"])
    assert not settings.docStoreConn.insert([added], index.collection, dataset)
    page = {
        "id": uuid4().hex,
        "doc_id": dataset,
        "compile_kwd": "wiki_page",
        "source_doc_ids": [source],
        "source_chunk_ids": [base["id"], disabled["id"], added["id"]],
        "content_with_weight": "Availability summary",
    }
    manifest = index.write([page])[0]

    def recall(expression: str = "", docs: list[str] | None = None) -> list[str]:
        with Session(env["engine"]) as db:
            snapshot = _research_sources(db, chat, 1)
        tools = _research_tools(chat, [], None, Dealer(settings.docStoreConn), [kb], None, None, {}, expression, docs, None, snapshot, False)
        asyncio.run(direct_search(tools, "availability dataset regression"))
        return [c["chunk_id"] for c in tools.kbinfos["chunks"]]

    try:
        assert recall() == [base["id"]]
        with Session(env["engine"]) as db:
            db.add(CompilationRow(tenant_id=owner, kb_id=dataset, doc_id=dataset, id=page["id"], kind="wiki_page", domain="wiki", payload=manifest))
            db.commit()
        assert recall() == [base["id"], added["id"]]
        assert recall(docs=[source]) == [base["id"], added["id"]]
        assert recall(docs=[]) == []
        assert recall("content_with_weight LIKE '%regression%'") == [base["id"]]
    finally:
        with Session(env["engine"]) as db:
            db.execute(sa.delete(CompilationRow).where(CompilationRow.kb_id == dataset, CompilationRow.id == page["id"]))
            db.commit()
        index.remove_verified([manifest])
        env["reader"].delete(index.collection, ids=[added["id"]])
        assert not env["reader"].query(index.collection, filter="pk in " + json.dumps([added["id"]]), output_fields=["pk"], consistency_level="Strong")
        assert recall() == [base["id"]]
