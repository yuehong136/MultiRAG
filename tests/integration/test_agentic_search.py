"""Chat HTTP through the registered model driver, real SQL and retrieval ranking."""

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
import requests
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from api.db import db_models
from api.db.db_models import CompilationRow, Conversation, Dialog, Document, Knowledgebase, TenantModel, TenantModelInstance, TenantModelProvider
from api.db.services import tenant_llm_service
from common import settings
from core.nlp.search import Dealer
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
        requests_seen.append(dict(req))
        if broken:
            raise RuntimeError("Controlled retrieval unavailable")
        chunk = {"kb_id": dataset, "doc_id": doc, "docnm_kwd": "channel.md", "content_with_weight": source, "content_ltks": "blue channel", "_score": 0.95}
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
            entry = {"id": page, "kb_id": dataset, "compile_kwd": "artifact_page", "source_doc_ids": [doc], "content_with_weight": "Compiled channel index"}
            writer.add(CompilationRow(tenant_id=owner, kb_id=dataset, id=page, domain="artifact", doc_id=dataset, kind="artifact_page", payload=entry))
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
