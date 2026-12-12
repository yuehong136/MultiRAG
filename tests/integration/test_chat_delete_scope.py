"""Authenticated chat deletion against the registered application and real PostgreSQL."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from api.db.db_models import APIToken, Conversation, Dialog, Tenant, User, UserTenant, get_async_db
from tests.support.resource_journal import ResourceJournal


def check_chat_deletion(client: httpx.Client, engine: sa.Engine, credential: str) -> None:
    from api.apps import manager

    journal = ResourceJournal("chat-delete")
    owner, team, member, first, single, last, peer, conversation, body_id = [uuid4().hex for _ in range(9)]
    ids = [first, single, last, peer, body_id]
    token = uuid4().hex
    journal.event("reserve-sql", database=engine.url.database, owners=[owner, team], chats=ids, conversation=conversation, membership=member)
    with Session(engine) as db:
        for account in (owner, team):
            db.add(User(id=account, email=account + "@example.test", nickname="Test owner", access_token="active"))
            db.add(Tenant(id=account, name="Chat test", llm_id="", embd_id="", asr_id="", img2txt_id="", parser_ids="naive"))
            db.add(UserTenant(id=account, user_id=account, tenant_id=account, role="owner", invited_by=account))
        db.add(UserTenant(id=member, user_id=owner, tenant_id=team, role="normal", invited_by=team))
        db.add(APIToken(tenant_id=owner, name="API test", token=token, dialog_id=first))
        for chat in ids:
            db.add(Dialog(id=chat, tenant_id=team if chat == peer else owner, name="Filtered" if chat in (first, peer) else chat, llm_id="local"))
        db.add(Conversation(id=conversation, dialog_id=first, name="kept", message=[{"role": "user", "content": "kept"}]))
        db.commit()
    bearer = token if credential == "api" else manager.create_access_token(data={"sub": owner})
    headers = {"Authorization": "Bearer " + bearer}
    path = "/api/v1/chats"

    def snapshot() -> dict[str, str]:
        with Session(engine) as reader:
            assert reader.scalar(sa.select(Conversation.message).where(Conversation.id == conversation)) == [{"role": "user", "content": "kept"}]
            assert reader.scalar(sa.select(APIToken.dialog_id).where(APIToken.tenant_id == owner)) == first
            return {row.id: row.status for row in reader.execute(sa.select(Dialog.id, Dialog.status).where(Dialog.id.in_(ids)))}

    def filtered() -> set[str]:
        result = client.get(path, params={"keywords": "FiLTerED"}, headers=headers).json()
        assert result["code"] == 0
        assert result["data"]["total"] == len(result["data"]["chats"])
        return {row["id"] for row in result["data"]["chats"]}

    def bulk(body: dict[str, Any]) -> httpx.Response:
        return client.request("DELETE", path, json=body, headers=headers)

    before = snapshot()
    assert filtered() == {first, peer}
    assert client.delete(path + "/" + first).status_code == 401
    assert client.post("/v1/dialog/rm", json={"dialog_ids": [first]}, headers=headers).status_code == 404
    for body in [{}, {"ids": []}, {"ids": None}, {"ids": ["  "]}, {"chat_id": ""}, {"delete_all": False}]:
        assert bulk(body).json()["data"] == {}
    assert client.delete(path, headers=headers).json()["data"] == {}
    for body in [{"delete_all": "true"}, {"delete_all": 1}, {"ids": None, "delete_all": True}, {"ids": [], "delete_all": True}, {"chat_id": first, "ids": [peer]}, {"dialog_ids": [first]}]:
        assert bulk(body).status_code in (400, 422)
    assert client.delete(path + "/" + peer, headers=headers).json()["code"] == 109
    assert snapshot() == before
    result = bulk({"ids": [first, peer, "missing", " " + first + " "]}).json()
    assert result["code"] == 0 and result["message"] == "Partially deleted 1 chats with 3 errors"
    assert result["data"] == {"success_count": 1, "failed_ids": [peer, "missing"], "errors": [f"Duplicate chat ids: {first}", f"Chat({peer}) not found.", "Chat(missing) not found."]}
    assert snapshot() == {**before, first: "0"}
    assert filtered() == {peer}
    assert bulk({"ids": [first, peer]}).json()["code"] == 102
    assert client.delete(path + "/" + single, headers=headers).json()["data"] is True
    assert client.delete(path + "/" + single, headers=headers).json()["code"] == 109
    assert bulk({"chat_id": body_id}).json()["data"] is True
    assert bulk({"delete_all": True}).json()["data"] == {"success_count": 1}
    assert bulk({"delete_all": True}).json()["data"] == {}
    after = snapshot()
    assert after == {chat: "1" if chat == peer else "0" for chat in ids}
    journal.event("readback", credential=credential, partial=result["data"], before=before, after=after, conversation_and_token_preserved=True, filtered_ids=sorted(filtered()))


@pytest.mark.parametrize("credential", ["jwt", "api"])
def test_delete_chats_scope(bootstrapped_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch, credential: str) -> None:
    from api.apps import app

    engine = create_async_engine(bootstrapped_engine.url, poolclass=NullPool, hide_parameters=True)

    async def session() -> AsyncIterator[AsyncSession]:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_async_db, session)
    client = TestClient(app)
    try:
        assert "/v1/dialog/rm" not in app.openapi()["paths"]
        check_chat_deletion(client, bootstrapped_engine, credential)
    finally:
        client.close()
        asyncio.run(engine.dispose())
