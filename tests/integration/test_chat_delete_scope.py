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
    for body in [
        {"ids": [first, None]},
        {"delete_all": "true"},
        {"delete_all": 1},
        {"ids": None, "delete_all": True},
        {"ids": [], "delete_all": True},
        {"chat_id": first, "ids": [peer]},
        {"dialog_ids": [first]},
    ]:
        assert bulk(body).status_code in (400, 422)
    repeated = client.request("DELETE", path, headers={**headers, "Content-Type": "application/json"}, content='{"delete_all":false,"delete_all":true}')
    assert repeated.status_code == 400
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

    # A database constraint simulates a real per-row write error in the middle
    # of a batch. The first commit and subsequent successful write must survive.
    prefix, blocked, suffix = [uuid4().hex for _ in range(3)]
    constraint = "test_delete_" + blocked
    journal.event("reserve-constraint", constraint=constraint, chats=[prefix, blocked, suffix])
    with Session(engine) as db:
        for row in (prefix, blocked, suffix):
            db.add(Dialog(id=row, tenant_id=owner, name=row, llm_id="local"))
        db.commit()
    with engine.begin() as writer:
        writer.execute(sa.text(f"ALTER TABLE usr_ai.t_ai_dialogs ADD CONSTRAINT {constraint} CHECK (id <> '{blocked}' OR status = '1')"))
    try:
        result = bulk({"ids": [prefix, blocked, suffix]}).json()
        assert result["code"] == 0 and result["data"] == {"success_count": 2, "failed_ids": [blocked], "errors": [f"Failed to delete chat {blocked}"]}
        with Session(engine) as reader:
            state = {row.id: row.status for row in reader.execute(sa.select(Dialog.id, Dialog.status).where(Dialog.id.in_([prefix, blocked, suffix])))}
            assert state == {prefix: "0", blocked: "1", suffix: "0"}
    finally:
        with engine.begin() as writer:
            writer.execute(sa.text(f"ALTER TABLE usr_ai.t_ai_dialogs DROP CONSTRAINT {constraint}"))
    assert bulk({"ids": [blocked]}).json()["data"] == {"success_count": 1}
    with Session(engine) as reader:
        assert reader.get(Dialog, blocked).status == "0"
        assert reader.scalar(sa.text("SELECT count(*) FROM pg_constraint WHERE conname=:name"), {"name": constraint}) == 0
    journal.event("write-error-recovery", state=state, retried=blocked, remaining_constraints=0)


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


def check_chat_top_k(client: httpx.Client, engine: sa.Engine, *, legacy: bool = False) -> dict[str, tuple[int, int]]:
    """Round-trip the same settings through REST and the Go dialog form."""
    from api.apps import manager

    journal = ResourceJournal("chat-top-k")
    owner = uuid4().hex
    journal.event("reserve-sql", database=engine.url.database, owner=owner, chats="owned by reserved tenant")
    with Session(engine) as db:
        db.add(User(id=owner, email=owner + "@example.test", nickname="Settings", access_token="active"))
        db.add(Tenant(id=owner, name="Chat settings", llm_id="", embd_id="", asr_id="", img2txt_id="", parser_ids="naive"))
        db.add(UserTenant(id=owner, user_id=owner, tenant_id=owner, role="owner", invited_by=owner))
        db.commit()
    headers = {"Authorization": "Bearer " + manager.create_access_token(data={"sub": owner})}
    path = "/api/v1/chats"

    def save(method: str, row: str, *, valid: bool = True, **settings: Any) -> str:
        target = path + ("/" + row if row else "")
        if legacy:
            method, target = "POST", "/v1/dialog/set"
            settings.update(dialog_id=row, prompt_config={"system": "Hello", "parameters": []})
        response = client.request(method, target, json=settings, headers=headers)
        body = response.json()
        if not valid:
            assert response.status_code in (200, 400, 422) and body.get("code", response.status_code) not in (0, 500), body
            return ""
        assert response.status_code == 200 and body["code"] == 0, body
        return str(body["data"]["id"])

    def snapshot() -> dict[str, tuple[int, int]]:
        with Session(engine) as reader:
            return {r.id: (r.top_k, r.top_n) for r in reader.execute(sa.select(Dialog.id, Dialog.top_k, Dialog.top_n).where(Dialog.tenant_id == owner))}

    def readback(expected: dict[str, tuple[int, int]]) -> None:
        assert snapshot() == expected
        for row, values in expected.items():
            body = client.get(path + "/" + row, headers=headers).json()
            assert body["code"] == 0, body
            assert (body["data"]["top_k"], body["data"]["top_n"]) == values
        journal.event("http-sql-readback", legacy=legacy, settings=expected)

    first = save("POST", "", name="A", top_k=17, top_n=3)
    second = save("POST", "", name="B", top_k=83, top_n=6)
    default = save("POST", "", name="C")
    expected = {first: (17, 3), second: (83, 6), default: (1024, 6)}
    readback(expected)
    for method, row, top_k, top_n in [("PATCH", first, 31, 3), ("PUT", second, 129, 8), ("PATCH", first, 73, 5), ("PUT", first, 73, 5), ("PUT", default, 1, 6), ("PATCH", default, 2048, 6)]:
        assert save(method, row, name=row, top_k=top_k, top_n=top_n) == row
        expected[row] = (top_k, top_n)
        readback(expected)
    with engine.begin() as writer:
        writer.execute(sa.update(Dialog).where(Dialog.id == default).values(top_k=3000))
    expected[default] = (3000, 6)
    readback(expected)
    for row in (first, default):
        assert save("PATCH", row, description="unrelated", top_n=expected[row][1]) == row
        assert save("PUT", row, name="rename-" + row, top_k=expected[row][0], top_n=expected[row][1]) == row
        readback(expected)
        with Session(engine) as db:
            assert db.scalar(sa.select(Dialog.name).where(Dialog.id == row)) == "rename-" + row
    for value in (True, False, "8", 1.5, None, 0, -1, 2049, 3001, 10001):
        for method, selected in (("POST", ""), ("PATCH", first), ("PUT", default)):
            save(method, selected, valid=False, name="invalid", top_k=value)
            assert snapshot() == expected
    with Session(engine) as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(Dialog).where(Dialog.tenant_id == owner, Dialog.name == "invalid")) == 0
    journal.event("invalid-settings", cases=30, unchanged=expected)
    return expected


def test_chat_top_k(bootstrapped_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.apps import app

    engine = create_async_engine(bootstrapped_engine.url, poolclass=NullPool, hide_parameters=True)

    async def session() -> AsyncIterator[AsyncSession]:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_async_db, session)
    client = TestClient(app)
    try:
        check_chat_top_k(client, bootstrapped_engine)
    finally:
        client.close()
        asyncio.run(engine.dispose())
