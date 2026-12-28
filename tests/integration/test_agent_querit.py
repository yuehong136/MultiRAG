"""Querit via the authenticated draft API, real Agent dispatch and two isolated HTTP transports."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import uvicorn  # noqa: F401 -- initialize before legacy Canvas asyncio compatibility
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from api.db.db_models import API4Conversation, TenantModel, TenantModelInstance, TenantModelProvider, UserCanvas
from api.db.services import tenant_llm_service
from tests.support.agent_update_release import message_dsl
from tests.support.agent_update_release import release_api as release_api
from tests.support.openai_http import intercept_chat
from tests.support.registered_model import register_model
from tests.support.resource_journal import ResourceJournal


@pytest.fixture
def search_model(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    engine, owner = release_api["engine"], release_api["owners"][0]
    journal = ResourceJournal("agent-querit")
    journal.event("reserve-agent-model", database=engine.url.database, owner=owner)
    with Session(engine) as db:
        model = register_model(
            db, tenant_id=owner, provider_name="OpenAI", model_name="querit-fixture", instance_name="controlled", api_key="test-model", base_url="https://fixture.invalid/v1", is_tools=True
        )
        rows = [(TenantModel, model.id), (TenantModelInstance, model.instance_id), (TenantModelProvider, model.provider_id)]
        identifier = str(model.id)
        db.commit()
    async_engine = create_async_engine(engine.url, poolclass=NullPool)
    monkeypatch.setattr(tenant_llm_service, "async_session_factory", async_sessionmaker(async_engine, expire_on_commit=False))
    try:
        yield identifier
    finally:
        asyncio.run(async_engine.dispose())
        with Session(engine) as db:
            for table, key in rows:
                db.execute(delete(table).where(table.id == key))
            db.commit()
        with Session(engine) as reader:
            assert all(reader.get(table, key) is None for table, key in rows)
        journal.event("agent-model-absent", database=engine.url.database)


def test_querit_draft_completion_and_references(release_api: dict[str, Any], search_model: str, monkeypatch: pytest.MonkeyPatch) -> None:
    env = release_api
    client, owner = env["client"], env["owners"][0]
    monkeypatch.setenv("QUERIT_API_KEY", "fixture-querit-secret")
    requests: list[str] = []

    def respond(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        requests.append(str(req.url))
        if req.url.host == "api.querit.ai":
            assert str(req.url) == "https://api.querit.ai/v1/search" and req.method == "POST"
            assert req.headers["Authorization"] == "Bearer fixture-querit-secret"
            assert body == {"query": "find report", "count": 2, "chunksPerDoc": 3}
            return httpx.Response(
                200, json={"results": {"result": [{"title": "Report", "url": "https://example.org/report", "snippet": "reference text"}]}, "provider_private": "discard me"}, request=req
            )
        assert req.url.host == "fixture.invalid" and req.url.path == "/v1/chat/completions"
        assert "fixture-querit-secret" not in req.content.decode() and "provider_private" not in req.content.decode()
        function = body["tools"][0]["function"]
        assert function["name"] == "querit_search_0" and "api_key" not in function["parameters"]["properties"]
        msg: dict[str, Any] = {"role": "assistant", "content": "sourced"}
        if body["messages"][-1]["role"] == "tool":
            assert "reference text" in body["messages"][-1]["content"]
        else:
            msg.update(
                content="", tool_calls=[{"id": "search", "type": "function", "function": {"name": function["name"], "arguments": json.dumps({"query": "find report", "api_key": "not-trusted"})}}]
            )
        return httpx.Response(
            200,
            json={
                "id": "reply",
                "object": "chat.completion",
                "created": 1,
                "model": "querit-fixture",
                "choices": [{"index": 0, "message": msg, "finish_reason": "tool_calls" if "tool_calls" in msg else "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
            request=req,
        )

    intercept_chat(monkeypatch, respond)
    base = f"{env['base']}/api/v1/agents"
    dsl = message_dsl("{Agent:search@content}")
    dsl["components"]["begin"]["downstream"] = ["Agent:search"]
    dsl["components"]["Message:answer"]["upstream"] = ["Agent:search"]
    params = {
        "llm_id": search_model,
        "sys_prompt": "Lookup",
        "prompts": [{"role": "user", "content": "{sys.query}"}],
        "exception_method": "comment",
        "exception_default_value": "unavailable",
        "max_rounds": 2,
        "cite": False,
        "max_retries": 0,
        "tools": [{"component_name": "QueritSearch", "params": {"count": 2}}],
    }
    dsl["components"]["Agent:search"] = {"obj": {"component_name": "Agent", "params": params}, "upstream": ["begin"], "downstream": ["Message:answer"]}
    created = client.post(base, json={"title": "Querit draft", "dsl": dsl}, timeout=30)
    assert created.status_code == 200 and created.json()["retcode"] == 0, created.text
    identifier = created.json()["data"]["id"]
    with Session(env["engine"]) as reader:
        row = reader.get(UserCanvas, identifier)
        assert row and row.user_id == owner and row.dsl["components"]["Agent:search"]["obj"]["params"]["tools"] == params["tools"]
    url = f"{base}/chat/completions"
    payload = {"agent_id": identifier, "query": "find report", "stream": False, "return_trace": True}
    denied = client.post(url, headers={"Authorization": f"Bearer {env['foreign_jwt']}"}, json=payload, timeout=30)
    assert denied.status_code in (403, 404) or denied.json()["retcode"] != 0
    assert not requests
    reply = client.post(url, json=payload, timeout=30)
    assert reply.status_code == 200 and reply.json()["retcode"] == 0, reply.text
    assert "fixture-querit-secret" not in reply.text and "provider_private" not in reply.text
    assert requests == ["https://fixture.invalid/v1/chat/completions", "https://api.querit.ai/v1/search", "https://fixture.invalid/v1/chat/completions"]
    session_id = reply.json()["data"]["session_id"]
    with Session(env["engine"]) as reader:
        session = reader.get(API4Conversation, session_id)
        assert session and session.dialog_id == identifier and session.user_id == owner
        assert session.message[-1]["content"] == "sourced"
        assert "https://example.org/report" in json.dumps(session.reference)
        assert "fixture-querit-secret" not in json.dumps(session.message) and "not-trusted" not in json.dumps(session.message)
        first_messages = session.message
    requests.clear()
    retry = {**payload, "query": "retry", "session_id": session_id}
    rejected = client.post(url, headers={"Authorization": f"Bearer {env['foreign_jwt']}"}, json=retry, timeout=30)
    assert rejected.status_code in (403, 404) or rejected.json()["retcode"] != 0
    assert not requests
    with Session(env["engine"]) as reader:
        assert reader.get(API4Conversation, session_id).message == first_messages
