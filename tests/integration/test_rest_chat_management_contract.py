"""Registered REST management routes with authenticated SQL roundtrips."""

import json
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any
from uuid import uuid4

import pytest
import requests
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import Conversation, Dialog, File, Tenant, TenantModelProvider, UserTenant
from common.constants import RetCode
from tests.support.registered_model import register_model
from tests.support.rest_chat_contract import RestChatContract
from tests.support.rest_chat_contract import rest_chat_contract as rest_chat_contract
from tests.support.rest_chat_contract import runtime_upload_api as runtime_upload_api
from tests.support.runtime_upload import read_object


@pytest.mark.parametrize("credential", ["jwt", "api_key"])
def test_create_patch_replace_and_projection(rest_chat_contract: RestChatContract, credential: str) -> None:
    ctx = rest_chat_contract
    owner = ctx.runtime["owners"][credential == "api_key"]
    with Session(ctx.runtime["engine"]) as db:
        db.execute(sa.update(Tenant).where(Tenant.id == owner).values(llm_id="stale-display-name"))
        db.commit()
    chat = ctx.create_chat(credential=credential, name="  管理合同  ", llm_id=None, icon="data:image/png;base64,c2NyYXRjaA==")
    chat_id = chat["id"]
    assert chat["name"] == "管理合同" and chat["tenant_id"] == owner
    assert chat["llm_id"] == ctx.model_id("chat", credential=credential) and chat["llm_setting"] == {}
    assert chat["dataset_ids"] == [] and chat["kb_names"] == []
    assert chat["meta_data_filter"] == {}
    assert "{knowledge}" in chat["prompt_config"]["system"]
    assert chat["prompt_config"]["parameters"] == [{"key": "knowledge", "optional": False}, {"key": "date", "optional": True}]
    assert not {"kb_ids", "avatar", "prompt", "llm"}.intersection(chat)
    row = ctx.read_chat(chat_id)
    assert row["tenant_llm_id"] == chat["llm_id"]
    assert row["tenant_id"] == owner and row["kb_ids"] == [] and row["icon"] == chat["icon"]
    for field in ("name", "llm_id", "llm_setting", "prompt_config", "meta_data_filter"):
        assert row[field] == chat[field]

    patch = {"prompt_config": {"prologue": "你好", "quote": False}, "llm_setting": {"temperature": 0}, "tenant_id": "forged", "kb_names": ["response only"]}
    response = ctx.request("PATCH", f"/chats/{chat_id}", credential=credential, json=patch)
    assert response.status_code == 200 and response.json()["code"] == 0, response.text
    actual = ctx.read_chat(chat_id)
    assert actual["prompt_config"] == {**chat["prompt_config"], "prologue": "你好", "quote": False}
    assert actual["llm_setting"] == {"temperature": 0} and actual["tenant_id"] == owner
    response = ctx.request("PUT", f"/chats/{chat_id}", credential=credential, json={"llm_setting": {"top_p": 0.5}, "prompt_config": {"system": "replacement", "parameters": []}})
    assert response.status_code == 200 and response.json()["code"] == 0, response.text
    actual = ctx.read_chat(chat_id)
    assert actual["llm_setting"] == {"top_p": 0.5}
    assert actual["prompt_config"] == {"system": "replacement", "parameters": []}
    read = ctx.request("GET", f"/chats/{chat_id}", credential=credential).json()
    assert read["code"] == 0 and read["data"]["prompt_config"] == actual["prompt_config"]


def test_chat_model_changes_bind_only_submitted_references(rest_chat_contract: RestChatContract) -> None:
    ctx = rest_chat_contract
    owner = ctx.runtime["owners"][0]
    with Session(ctx.runtime["engine"]) as db:

        def register(name: str, capability: str, instance: str, status: str = "active") -> str:
            return register_model(db, tenant_id=owner, provider_name=ctx.factory, model_name=name, model_types=(capability,), instance_name=instance, status=status).id

        vision = register("vision", "image2text", "camera")
        other_vision = register("vision", "image2text", "other-camera")
        other_ranker = register("rerank", "rerank", "other-ranker")
        disabled = register("chat", "chat", "offline", "inactive")
        db.commit()

    forged = {"tenant_llm_id": ctx.model_id("chat", credential="api_key"), "tenant_rerank_id": ctx.model_id("rerank", credential="api_key")}
    chat_id = ctx.create_chat(llm_id=ctx.model_id("chat"), rerank_id=ctx.model_id("rerank"), **forged)["id"]
    path = f"/chats/{chat_id}"

    def stored(llm: str, ranker: str) -> None:
        row = ctx.read_chat(chat_id)
        assert (row["llm_id"], row["tenant_llm_id"]) == (llm, llm or None)
        assert (row["rerank_id"], row["tenant_rerank_id"]) == (ranker, ranker or None)

    def update(method: str, **fields: Any) -> None:
        reply = ctx.request(method, path, json=fields)
        assert reply.status_code == 200 and reply.json()["code"] == 0

    stored(ctx.model_id("chat"), ctx.model_id("rerank"))
    update("PATCH", description="Keep both", **forged)
    stored(ctx.model_id("chat"), ctx.model_id("rerank"))
    update("PUT", llm_setting={"model_type": ["vision"], "temperature": 0}, llm_id=vision, rerank_id=other_ranker, **forged)
    stored(vision, other_ranker)
    update("PATCH", llm_setting={"top_p": 0}, llm_id=other_vision)
    stored(other_vision, other_ranker)
    assert ctx.read_chat(chat_id)["llm_setting"] == {"model_type": ["vision"], "temperature": 0, "top_p": 0}
    update("PATCH", llm_id=vision, rerank_id="", **forged)
    stored(vision, "")
    before = ctx.snapshot()
    for method in ("PUT", "PATCH"):
        for fields in [
            {"llm_setting": {"model_type": "chat"}},
            {"llm_id": False},
            {"rerank_id": []},
            {"llm_id": disabled, "llm_setting": {"model_type": "chat"}},
            {"llm_id": forged["tenant_llm_id"]},
            {"rerank_id": forged["tenant_rerank_id"]},
        ]:
            assert ctx.request(method, path, json=fields).json()["code"] == RetCode.DATA_ERROR
            assert ctx.snapshot() == before
    for key in ("llm_id", "rerank_id"):
        assert ctx.request("POST", "/chats", json={"name": uuid4().hex, key: 0}).json()["code"] == RetCode.DATA_ERROR
        assert ctx.snapshot() == before
    with Session(ctx.runtime["engine"]) as db:
        provider = db.scalars(sa.select(TenantModelProvider).filter_by(tenant_id=owner, provider_name=ctx.factory)).one()
        provider.status = "inactive"
        db.commit()
    for fields in ({"llm_id": other_vision}, {"rerank_id": other_ranker}):
        assert ctx.request("PATCH", path, json=fields).json()["code"] == RetCode.DATA_ERROR
        assert ctx.snapshot() == before
    update("PUT", llm_id=None, rerank_id=None, **forged)
    stored("", "")


def test_dataset_and_model_guards_preserve_sql(rest_chat_contract: RestChatContract) -> None:
    ctx = rest_chat_contract
    chat = ctx.create_chat(dataset_ids=[ctx.datasets["parsed"]], rerank_id=ctx.model_id("rerank"), llm_id=ctx.model_id("chat"))
    assert chat["dataset_ids"] == [ctx.datasets["parsed"]] and chat["kb_names"] == ["parsed"]
    with Session(ctx.runtime["engine"]) as db:
        db.execute(sa.update(Dialog).where(Dialog.id == chat["id"]).values(kb_ids=[ctx.datasets["parsed"], ctx.datasets["parsed"]]))
        db.commit()
    response = ctx.request("GET", f"/chats/{chat['id']}").json()
    assert response["code"] == 0 and response["data"]["dataset_ids"] == [ctx.datasets["parsed"]] and response["data"]["kb_names"] == ["parsed"]
    row = ctx.read_chat(chat["id"])
    assert row["kb_ids"] == [ctx.datasets["parsed"], ctx.datasets["parsed"]]
    assert row["llm_id"] == row["tenant_llm_id"] == ctx.model_id("chat")
    assert row["rerank_id"] == row["tenant_rerank_id"] == ctx.model_id("rerank")
    before = ctx.snapshot()
    invalid_fields: list[dict[str, Any]] = [
        {"name": " "},
        {"name": 1},
        {"name": "中" * 86},
        {"dataset_ids": "wrong"},
        {"dataset_ids": [ctx.datasets["foreign"]]},
        {"dataset_ids": [ctx.datasets["unparsed"]]},
        {"dataset_ids": [uuid4().hex]},
        {"llm_id": "missing-model"},
        {"llm_id": uuid4().hex},
        {"llm_id": ctx.model_id("chat", credential="api_key")},
        {"rerank_id": ctx.model_id("rerank", credential="api_key")},
        {"rerank_id": "missing-reranker"},
        {"llm_setting": []},
        {"prompt_config": "wrong"},
        {"prompt": {}},
        {"llm": {}},
        {"avatar": "legacy"},
    ]
    for fields in invalid_fields:
        for method, path in (("POST", "/chats"), ("PATCH", f"/chats/{chat['id']}"), ("PUT", f"/chats/{chat['id']}")):
            response = ctx.request(method, path, json={"name": uuid4().hex, **fields})
            assert response.status_code == 200 and response.json()["code"] == RetCode.DATA_ERROR, (fields, response.text)
            assert ctx.snapshot() == before
    response = ctx.request("POST", "/chats", json={"name": uuid4().hex, "tenant_id": ctx.runtime["owners"][1]})
    assert response.status_code == 200 and response.json()["code"] == RetCode.DATA_ERROR
    assert ctx.snapshot() == before
    longest = ctx.create_chat(name="a" * 255)
    assert ctx.read_chat(longest["id"])["name"] == "a" * 255
    duplicate = ctx.request("POST", "/chats", json={"name": longest["name"]})
    assert duplicate.json()["code"] == RetCode.DATA_ERROR


@pytest.mark.parametrize("credential", ["jwt", "api_key"])
def test_list_pagination_sort_and_authorized_owners(rest_chat_contract: RestChatContract, credential: str) -> None:
    ctx = rest_chat_contract
    index = credential == "api_key"
    owner, other = ctx.runtime["owners"][index], ctx.runtime["owners"][not index]
    own = [ctx.create_chat(credential=credential, name=f"ordered-{i}") for i in range(5)]
    foreign = ctx.create_chat(credential="jwt" if index else "api_key", name="foreign")
    before = ctx.snapshot()
    for page, expected in ((1, own[:2]), (2, own[2:4]), (3, own[4:]), (4, [])):
        response = ctx.request("GET", "/chats", credential=credential, params={"page": page, "page_size": 2, "orderby": "name", "desc": False})
        assert response.status_code == 200 and response.json()["code"] == 0
        data = response.json()["data"]
        assert data["total"] == 5 and [item["id"] for item in data["chats"]] == [item["id"] for item in expected]
    for params, ids in (({"keywords": "ordered-2"}, [own[2]["id"]]), ({"id": own[0]["id"], "keywords": "missing"}, [own[0]["id"]]), ({"name": "ordered-1"}, [own[1]["id"]])):
        data = ctx.request("GET", "/chats", credential=credential, params=params).json()["data"]
        assert [item["id"] for item in data["chats"]] == ids and data["total"] == len(ids)
    unpaged = ctx.request("GET", "/chats", credential=credential, params={"orderby": "name", "desc": "FaLSe"})
    assert unpaged.status_code == 200 and unpaged.json()["code"] == 0
    assert [item["id"] for item in unpaged.json()["data"]["chats"]] == [item["id"] for item in own]
    for params in ({"page": "invalid", "page_size": 2}, {"page": -1, "page_size": 2}, {"page_size": "invalid"}, {"page_size": "NaN"}, {"page": 0}, {"page_size": 0}):
        response = ctx.request("GET", "/chats", credential=credential, params={**params, "orderby": "name", "desc": "FaLSe"})
        assert response.status_code == 422, (params, response.text)
        assert ctx.snapshot() == before
    assert ctx.request("GET", "/chats", credential=credential, params={"desc": "invalid"}).status_code == 422
    assert ctx.request("GET", "/chats", credential=credential, params={"orderby": "unknown"}).json() == {"code": 101, "message": "invalid orderby field: unknown"}
    denied = ctx.request("GET", "/chats", credential=credential, params={"owner_ids": other}).json()
    assert denied["code"] == RetCode.OPERATING_ERROR and ctx.snapshot() == before
    membership_id = uuid4().hex
    ctx.runtime["record"]["rest_chat"]["membership"] = membership_id
    ctx.runtime["record_path"].write_text(json.dumps(ctx.runtime["record"]))
    with Session(ctx.runtime["engine"]) as db:
        db.add(UserTenant(id=membership_id, user_id=owner, tenant_id=other, role="normal", invited_by=other))
        db.commit()
    for params in ({}, [("owner_ids", owner), ("owner_ids", other)]):
        data = ctx.request("GET", "/chats", credential=credential, params=params).json()["data"]
        assert data["total"] == 6 and {item["id"] for item in data["chats"]} == {item["id"] for item in [*own, foreign]}
    assert ctx.request("GET", f"/chats/{foreign['id']}", credential=credential).json()["code"] == 0
    for method, path, body in (("PATCH", f"/chats/{foreign['id']}", {"name": "denied"}), ("DELETE", f"/chats/{foreign['id']}", None)):
        assert ctx.request(method, path, credential=credential, json=body).json()["code"] == RetCode.AUTHENTICATION_ERROR
    for role, status, tenant_status in (("normal", "0", "1"), ("invite", "1", "1"), ("normal", "1", "0")):
        with Session(ctx.runtime["engine"]) as db:
            db.execute(sa.update(UserTenant).where(UserTenant.id == membership_id).values(role=role, status=status))
            db.execute(sa.update(Tenant).where(Tenant.id == other).values(status=tenant_status))
            db.commit()
        for selector in (foreign["id"], "unknown"):
            rejected = ctx.request("GET", f"/chats/{selector}", credential=credential)
            assert rejected.status_code == 200 and rejected.json() == {"code": RetCode.AUTHENTICATION_ERROR, "message": "no authorization", "data": False}
        assert ctx.request("GET", "/chats", credential=credential).json()["data"]["total"] == 5
    with Session(ctx.runtime["engine"]) as db:
        db.execute(sa.update(Tenant).where(Tenant.id == other).values(status="1"))
        db.commit()
    assert ctx.snapshot() == before


@pytest.mark.parametrize("credential", ["jwt", "api_key"])
def test_bulk_delete_partial_duplicate_and_scope(rest_chat_contract: RestChatContract, credential: str) -> None:
    ctx = rest_chat_contract
    own = [ctx.create_chat(credential=credential) for _ in range(3)]
    foreign = ctx.create_chat(credential="jwt" if credential == "api_key" else "api_key")
    before = ctx.snapshot()
    for body in ({}, {"ids": []}, {"ids": None}):
        assert ctx.request("DELETE", "/chats", credential=credential, json=body).json()["code"] == 0
        assert ctx.snapshot() == before
    assert ctx.request("DELETE", "/chats", credential=credential, json={"ids": "invalid"}).status_code == 422
    result = ctx.request("DELETE", "/chats", credential=credential, json={"ids": [own[0]["id"], own[0]["id"], foreign["id"], "missing"]}).json()
    assert result["code"] == 0 and result["data"]["success_count"] == 1
    assert len(result["data"]["errors"]) == 3
    assert ctx.read_chat(own[0]["id"])["status"] == "0"
    assert all(ctx.read_chat(item["id"])["status"] == "1" for item in [*own[1:], foreign])
    before = ctx.snapshot()
    assert ctx.request("DELETE", "/chats", credential=credential, json={"ids": [own[0]["id"], foreign["id"]]}).json()["code"] == RetCode.DATA_ERROR
    assert ctx.snapshot() == before
    result = ctx.request("DELETE", "/chats", credential=credential, json={"delete_all": True}).json()
    assert result["code"] == 0 and result["data"]["success_count"] == 2
    assert ctx.read_chat(foreign["id"])["status"] == "1"


def test_concurrent_and_hundred_chat_batch_delete(rest_chat_contract: RestChatContract) -> None:
    ctx = rest_chat_contract
    owner = ctx.runtime["owners"][0]
    ids = [uuid4().hex for _ in range(106)]
    ctx.runtime["record"]["rest_chat"]["bulk_chats"] = ids
    ctx.runtime["record_path"].write_text(json.dumps(ctx.runtime["record"]))
    with Session(ctx.runtime["engine"]) as db:
        db.add_all([Dialog(id=chat_id, tenant_id=owner, name=chat_id, llm_id=ctx.model_id("chat"), tenant_llm_id=ctx.model_id("chat")) for chat_id in ids])
        db.commit()

    def delete_one(chat_id: str) -> dict[str, Any]:
        return ctx.request("DELETE", "/chats", json={"ids": [chat_id]}).json()

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(delete_one, ids[:6]))
    assert all(result["code"] == 0 and result["data"]["success_count"] == 1 for result in results)
    result = ctx.request("DELETE", "/chats", json={"ids": ids[6:]}).json()
    assert result["code"] == 0 and result["data"]["success_count"] == 100
    with Session(ctx.runtime["engine"]) as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(Dialog).where(Dialog.id.in_(ids), Dialog.status == "0")) == 106


@pytest.mark.parametrize("credential", ["jwt", "api_key"])
def test_session_projection_partial_delete_and_denial(rest_chat_contract: RestChatContract, credential: str) -> None:
    ctx = rest_chat_contract
    other = "jwt" if credential == "api_key" else "api_key"
    owner = ctx.runtime["owners"][credential == "api_key"]
    chat, foreign = ctx.create_chat(credential=credential, prompt_config={"prologue": "welcome"}), ctx.create_chat(credential=other)
    sessions = []
    for name in ("first", "second"):
        body = ctx.request("POST", f"/chats/{chat['id']}/sessions", credential=credential, json={"name": f"  {name}  ", "user_id": "forged"}).json()
        assert body["code"] == 0
        session = body["data"]
        assert session["chat_id"] == chat["id"] and session["user_id"] == owner
        assert session["messages"] == [{"role": "assistant", "content": "welcome"}]
        assert not {"dialog_id", "message"}.intersection(session)
        persisted = ctx.read_session(session["id"])
        assert persisted["name"] == name and persisted["user_id"] == owner
        sessions.append(session["id"])
    foreign_session = ctx.request("POST", f"/chats/{foreign['id']}/sessions", credential=other, json={}).json()["data"]["id"]
    listing = ctx.request("GET", f"/chats/{chat['id']}/sessions", credential=credential, params={"page": 1, "page_size": 1, "orderby": "name", "desc": False}).json()
    assert listing["code"] == 0 and [item["id"] for item in listing["data"]] == sessions[:1]
    before = ctx.snapshot()
    for method, path, body in (
        ("POST", f"/chats/{foreign['id']}/sessions", {}),
        ("PATCH", f"/chats/{chat['id']}/sessions/{foreign_session}", {"name": "denied"}),
        ("DELETE", f"/chats/{chat['id']}/sessions", {"ids": [foreign_session]}),
    ):
        assert ctx.request(method, path, credential=credential, json=body).json()["code"] != 0
        assert ctx.snapshot() == before
    path = f"/chats/{chat['id']}/sessions"
    for invalid in ({"ids": [], "delete_all": True}, {"ids": None, "delete_all": True}, {"delete_all": "true"}, {"delete_all": 1}, {"session_ids": [], "delete_all": True}):
        assert ctx.request("DELETE", path, credential=credential, json=invalid).status_code == 422
        assert ctx.snapshot() == before
    repeated = requests.delete(
        f"{ctx.runtime['base']}/api/v1{path}",
        headers={"Authorization": f"Bearer {ctx.runtime[credential]}", "Content-Type": "application/json"},
        timeout=30,
        data='{"delete_all":false,"delete_all":true}',
    )
    assert repeated.status_code == 400
    assert ctx.snapshot() == before
    result = ctx.request("DELETE", f"/chats/{chat['id']}/sessions", credential=credential, json={"ids": [sessions[0], sessions[0], foreign_session, "missing"]}).json()
    assert result["code"] == 0 and result["data"]["success_count"] == 1 and len(result["data"]["errors"]) == 3
    assert ctx.read_session(sessions[0]) is None and ctx.read_session(foreign_session) is not None
    assert ctx.request("DELETE", f"/chats/{chat['id']}/sessions", credential=credential, json={"delete_all": True}).json()["code"] == 0
    with Session(ctx.runtime["engine"]) as db:
        assert not list(db.scalars(sa.select(Conversation).where(Conversation.dialog_id == chat["id"])))


def test_unauthenticated_management_has_no_effect(rest_chat_contract: RestChatContract) -> None:
    ctx = rest_chat_contract
    chat = ctx.create_chat()
    before = ctx.snapshot()
    for method, path, body in (("POST", "/chats", {"name": "denied"}), ("GET", "/chats", None), ("PATCH", f"/chats/{chat['id']}", {"name": "denied"}), ("DELETE", "/chats", {"delete_all": True})):
        assert ctx.request(method, path, credential=None, json=body).status_code == 401
    assert ctx.snapshot() == before


@pytest.mark.parametrize("credential", ["jwt", "api_key"])
def test_session_concurrent_crud_and_hundred_delete(rest_chat_contract: RestChatContract, credential: str) -> None:
    ctx = rest_chat_contract
    chat = ctx.create_chat(credential=credential)
    path = f"/chats/{chat['id']}/sessions"

    def create(index: int) -> dict[str, Any]:
        response = ctx.request("POST", path, credential=credential, json={"name": f"session-{index:03d}"})
        assert response.status_code == 200 and response.json()["code"] == 0, response.text
        return response.json()["data"]

    with ThreadPoolExecutor(max_workers=5) as pool:
        sessions = list(pool.map(create, range(20)))
    ids = [item["id"] for item in sessions]
    assert len(set(ids)) == 20
    assert all(ctx.read_session(identifier)["dialog_id"] == chat["id"] for identifier in ids)

    def update(identifier: str) -> None:
        name = f"updated-{identifier}"
        for _ in range(2):
            response = ctx.request("PATCH", f"{path}/{identifier}", credential=credential, json={"name": name})
            assert response.status_code == 200 and response.json()["code"] == 0, response.text
        assert ctx.read_session(identifier)["name"] == name

    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(update, ids))

    def read(_: int) -> set[str]:
        response = ctx.request("GET", path, credential=credential, params={"page_size": 100})
        assert response.status_code == 200 and response.json()["code"] == 0, response.text
        return {item["id"] for item in response.json()["data"]}

    with ThreadPoolExecutor(max_workers=5) as pool:
        assert all(actual == set(ids) for actual in pool.map(read, range(10)))

    def delete(identifier: str) -> None:
        response = ctx.request("DELETE", path, credential=credential, json={"ids": [identifier]})
        assert response.status_code == 200 and response.json()["code"] == 0, response.text
        assert response.json()["data"] is True
        assert ctx.read_session(identifier) is None

    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(delete, ids))
        bulk = list(pool.map(create, range(100)))
    bulk_ids = [item["id"] for item in bulk]
    assert len(set(bulk_ids)) == 100
    assert all(ctx.read_session(identifier) is not None for identifier in bulk_ids)
    first = ctx.request("GET", path, credential=credential)
    assert first.status_code == 200 and first.json()["code"] == 0, first.text
    assert len(first.json()["data"]) == 30 and {item["id"] for item in first.json()["data"]} <= set(bulk_ids)
    response = ctx.request("DELETE", path, credential=credential, json={"ids": bulk_ids})
    assert response.status_code == 200 and response.json()["code"] == 0, response.text
    assert response.json()["data"] is True
    assert all(ctx.read_session(identifier) is None for identifier in bulk_ids)
    assert read(0) == set()


def test_session_filters_stable_pages_and_strict_query(rest_chat_contract: RestChatContract) -> None:
    ctx = rest_chat_contract
    chat = ctx.create_chat()
    path = f"/chats/{chat['id']}/sessions"
    sessions = []
    for name in ["same"] * 5 + ["other", "final"]:
        response = ctx.request("POST", path, json={"name": name})
        assert response.status_code == 200 and response.json()["code"] == 0, response.text
        sessions.append(response.json()["data"])
    # Force tied sort values; stable paging must still include each ID once.
    ids = [item["id"] for item in sessions]
    ctx.runtime["journal"].event("reserve-session-sort-fixture", ids=ids, table="conversation")
    with Session(ctx.runtime["engine"]) as db:
        db.execute(sa.update(Conversation).where(Conversation.id.in_(ids)).values(create_time=1234567890000))
        db.commit()
    before = ctx.snapshot()
    for descending in (False, True):
        expected = sorted(ids, reverse=descending)
        actual = []
        for page in range(1, 6):
            response = ctx.request("GET", path, params={"page": page, "page_size": 2, "orderby": "create_time", "desc": descending})
            assert response.status_code == 200 and response.json()["code"] == 0, response.text
            actual.extend(item["id"] for item in response.json()["data"])
        assert actual == expected
    for params, expected in (
        ({"name": "same"}, ids[:5]),
        ({"id": ids[0]}, ids[:1]),
        ({"id": ids[0], "name": "other"}, []),
        ({"id": "missing"}, []),
        ({"user_id": ctx.runtime["owners"][1]}, []),
        ({}, ids),
    ):
        response = ctx.request("GET", path, params=params)
        assert response.status_code == 200 and response.json()["code"] == 0, response.text
        assert {item["id"] for item in response.json()["data"]} == set(expected)
    assert ctx.request("GET", path, params={"orderby": "unknown"}).json() == {"code": 101, "message": "invalid orderby field: unknown"}
    invalid = [
        {"page": 0, "page_size": 0},
        {"page": "-1"},
        {"page": "1.5"},
        {"page": "1.0"},
        {"page": "NaN"},
        {"page_size": "1.0"},
        {"page_size": "invalid"},
        {"page_size": "-1"},
        {"page_size": "101"},
        {"desc": "unknown"},
        [("page", "1"), ("page", "2")],
        [("page_size", "1"), ("page_size", "2")],
    ]
    for params in invalid:
        response = ctx.request("GET", path, params=params)
        assert response.status_code == 422, (params, response.text)
        assert ctx.snapshot() == before
    for order in ("name", "update_time"):
        response = ctx.request("GET", path, params={"orderby": order, "desc": False})
        assert response.status_code == 200 and response.json()["code"] == 0, response.text
        values = response.json()["data"]
        assert [(item[order], item["id"]) for item in values] == sorted((item[order], item["id"]) for item in values)
    assert ctx.snapshot() == before


def test_session_auth_validation_and_deleted_chat_preserve_sql(rest_chat_contract: RestChatContract) -> None:
    ctx = rest_chat_contract
    chat = ctx.create_chat()
    path = f"/chats/{chat['id']}/sessions"
    created = ctx.request("POST", path, json={"name": "kept"}).json()
    assert created["code"] == 0
    identifier = created["data"]["id"]
    before = ctx.snapshot()
    for method, target in (("PATCH", f"{path}/{identifier}"), ("DELETE", path)):
        for content in (None, {}):
            result = ctx.request(method, target, json=content)
            assert result.status_code == 200 and result.json()["code"] == 0, (method, content, result.text)
            if method == "PATCH":
                assert result.json()["data"]["id"] == identifier
            assert ctx.snapshot() == before
    for method, target in (("POST", path), ("PATCH", f"{path}/{identifier}"), ("DELETE", path)):
        result = requests.request(
            method, ctx.runtime["base"] + "/api/v1" + target, data=b'{"name":', headers={"Content-Type": "application/json", "Authorization": "Bearer " + ctx.runtime["jwt"]}, timeout=30
        )
        assert result.status_code == 200 and result.json() == {"code": 101, "message": "Malformed JSON syntax: Missing commas/brackets or invalid encoding"}, (method, result.text)
        null = requests.request(
            method, ctx.runtime["base"] + "/api/v1" + target, data=b"null", headers={"Content-Type": "application/json", "Authorization": "Bearer " + ctx.runtime["jwt"]}, timeout=30
        )
        assert null.status_code == 200 and null.json() == {"code": 101, "message": "Session request must be an object"}
        assert ctx.snapshot() == before
    for credential in (None, "invalid_token"):
        ctx.runtime["invalid_token"] = "invalid-token"
        for method, target, body in (("POST", path, {}), ("GET", path, None), ("PATCH", f"{path}/{identifier}", {"name": "denied"}), ("DELETE", path, {"ids": [identifier]})):
            response = ctx.request(method, target, credential=credential, json=body)
            assert response.status_code == 401, response.text
            assert ctx.snapshot() == before
    for name in ("", " ", 1):
        for method, target in (("POST", path), ("PATCH", f"{path}/{identifier}")):
            response = ctx.request(method, target, json={"name": name})
            if isinstance(name, str):
                assert response.status_code == 200 and response.json()["code"] == RetCode.DATA_ERROR, response.text
            else:
                assert response.status_code == 422, response.text
            assert ctx.snapshot() == before
    assert ctx.request("DELETE", "/chats", json={"ids": [chat["id"]]}).json()["code"] == 0
    before = ctx.snapshot()
    for method, target, body in (("POST", path, {}), ("GET", path, None), ("PATCH", f"{path}/{identifier}", {"name": "denied"}), ("DELETE", path, {"delete_all": True})):
        response = ctx.request(method, target, json=body)
        assert response.status_code == 200 and response.json()["code"] == RetCode.AUTHENTICATION_ERROR, response.text
        assert ctx.snapshot() == before


@pytest.mark.parametrize("credential", ["jwt", "api_key"])
def test_file_upload_persists_sql_and_object_bytes(runtime_upload_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, credential: str) -> None:
    import requests

    from api.apps.services import file_api_service

    env = runtime_upload_api
    owner = env["owners"][credential == "api_key"]
    folder, file_id = uuid4().hex, uuid4().hex
    name, blob = "uploaded.txt", b"uploaded bytes \xe4\xb8\xad\xe6\x96\x87"
    if credential == "jwt":
        blob += b"x" * (10 << 20)
    env["journal"].event("reserve-file-upload", database=env["engine"].url.database, owner=owner, folder=folder, file_id=file_id, bucket=env["bucket"], object_key=f"{folder}/{name}")

    @contextmanager
    def scratch_db() -> Iterator[Session]:
        with Session(env["engine"]) as db:
            yield db

    monkeypatch.setattr(file_api_service, "db_connection", scratch_db)
    monkeypatch.setattr(file_api_service, "get_uuid", lambda: file_id)
    try:
        with Session(env["engine"]) as db:
            db.add(File(id=folder, parent_id=folder, tenant_id=owner, created_by=owner, name="upload-folder", type="folder", location="", size=0))
            db.commit()
        url = f"{env['base']}/api/v1/files"
        prepared = requests.Request("POST", url, data={"parent_id": folder}, files={"file": (name, blob, "text/plain")}).prepare()
        body = prepared.body
        assert isinstance(body, bytes)
        headers = {"Authorization": f"Bearer {env[credential]}", "Content-Type": prepared.headers["Content-Type"]}
        monkeypatch.setenv("MAX_CONTENT_LENGTH", "1")
        monkeypatch.setenv("MAX_MULTIPART_CONTENT_LENGTH", str(len(body) - 1))
        bucket, key = env["storage_adapter"]._resolve_bucket_and_path(folder, name)
        for payload in (body, iter([body[:-3], body[-3:]])):
            denied = requests.post(url, headers=headers, data=payload, timeout=30)
            assert denied.status_code == 413, denied.text
            with env["engine"].connect() as reader:
                assert reader.scalar(sa.select(sa.func.count()).select_from(File).where(File.parent_id == folder)) == 1
            assert not any(item.object_name == key for item in env["storage"].list_objects(bucket, recursive=True))
        monkeypatch.setenv("MAX_MULTIPART_CONTENT_LENGTH", str(len(body)))
        response = requests.post(url, headers=headers, data=body, timeout=30)
        assert response.status_code == 200 and response.json()["code"] == 0, response.text
        data = response.json()["data"]
        assert len(data) == 1 and data[0]["id"] == file_id
        with Session(env["engine"]) as db:
            row = db.get(File, file_id)
            assert row is not None
            assert (row.name, row.parent_id, row.tenant_id, row.created_by, row.size, row.location) == (name, folder, owner, owner, len(blob), name)
        bucket, key = env["storage_adapter"]._resolve_bucket_and_path(folder, name)
        assert bucket == env["bucket"]
        assert read_object(env["storage"], bucket, key) == blob
        listing = requests.get(f"{env['base']}/api/v1/files", headers={"Authorization": f"Bearer {env[credential]}"}, params={"parent_id": folder}, timeout=30)
        assert listing.status_code == 200 and listing.json()["code"] == 0, listing.text
        assert [item["id"] for item in listing.json()["data"]["files"]] == [file_id]
        download = requests.get(f"{url}/{file_id}", headers={"Authorization": f"Bearer {env[credential]}"}, timeout=30)
        assert download.status_code == 200 and download.content == blob
        env["journal"].event("upload-readback", file_id=file_id, sql_committed=True, bytes_equal=True, listed=True, actual_body_limit=len(body), chunked_rejected=True)
    finally:
        with Session(env["engine"]) as db:
            db.execute(sa.delete(File).where(File.id.in_([file_id, folder])))
            db.commit()
        with env["engine"].connect() as connection:
            remaining = connection.scalar(sa.select(sa.func.count()).select_from(File).where(File.id.in_([file_id, folder])))
        env["journal"].event("upload-sql-cleanup-readback", ids=[file_id, folder], remaining=remaining)
        assert remaining == 0


def test_chat_metadata_filter_defaults_and_repair(rest_chat_contract: RestChatContract) -> None:
    ctx = rest_chat_contract
    chat = ctx.create_chat(meta_data_filter=None)
    chat_id = chat["id"]
    path = f"/chats/{chat_id}"
    assert chat["meta_data_filter"] == ctx.read_chat(chat_id)["meta_data_filter"] == {}
    with ctx.runtime["engine"].begin() as conn:
        conn.execute(sa.update(Dialog).where(Dialog.id == chat_id).values(meta_data_filter=sa.null()))
    assert ctx.read_chat(chat_id)["meta_data_filter"] is None
    assert ctx.request("GET", path).json()["data"]["meta_data_filter"] == {}
    for patch, expected in [
        ({"name": "edited"}, {}),
        ({"meta_data_filter": {"method": "manual"}}, {"method": "manual"}),
        ({"name": "edited"}, {"method": "manual"}),
        ({"meta_data_filter": None}, {}),
    ]:
        response = ctx.request("PATCH", path, json=patch).json()
        assert response["code"] == 0 and response["data"]["meta_data_filter"] == expected
        assert ctx.read_chat(chat_id)["meta_data_filter"] == expected
    before = ctx.snapshot()
    for method, url in [("POST", "/chats"), ("PUT", path), ("PATCH", path)]:
        assert ctx.request(method, url, json={"name": "invalid", "meta_data_filter": []}).json()["code"] != 0
    assert ctx.snapshot() == before


@pytest.mark.parametrize("greeting", [False, True])
def test_turn_feedback_and_delete_preserve_other_references(rest_chat_contract: RestChatContract, greeting: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.services.chunk_feedback_service import ChunkFeedbackService

    ctx = rest_chat_contract
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(ChunkFeedbackService, "apply_feedback", lambda **kwargs: calls.append(kwargs) or {})
    chat = ctx.create_chat()
    sessions = f"/chats/{chat['id']}/sessions"
    sid = ctx.request("POST", sessions, json={}).json()["data"]["id"]
    path = f"{sessions}/{sid}/messages"
    intro = [{"role": "assistant", "content": "welcome"}] if greeting else []
    turns = [{"role": role, "id": identifier} for identifier in "abc" for role in ["user", "assistant"]]
    refs = [None, {"chunks": [{"id": "middle"}]}, {"chunks": [{"id": "last"}]}]
    messages = intro + turns
    with ctx.runtime["engine"].begin() as conn:
        conn.execute(sa.update(Conversation).where(Conversation.id == sid).values(message={"messages": messages} if greeting else messages, reference=refs))
    before = ctx.snapshot()
    for method, suffix, data in [("DELETE", "missing", None), ("PUT", "missing/feedback", {"thumbup": True}), ("PUT", "b/feedback", {"thumbup": True, "feedback": 1})]:
        assert ctx.request(method, f"{path}/{suffix}", json=data).json()["code"] != 0
    assert ctx.request("DELETE", f"{path}/b", credential="api_key").json()["code"] != 0
    assert ctx.snapshot() == before and not calls
    for vote in (False, False, True):
        body = ctx.request("PUT", f"{path}/b/feedback", json={"thumbup": vote, "feedback": "reason"}).json()
        assert body["code"] == 0 and body["data"]["messages"][-3]["thumbup"] is vote
    assert "feedback" not in body["data"]["messages"][-3]
    assert [(call["reference"], call["is_positive"]) for call in calls] == [(refs[1], False), (refs[1], True), (refs[1], True)]
    result = ctx.request("DELETE", f"{path}/b").json()
    assert result["code"] == 0 and result["data"]["messages"] == intro + turns[:2] + turns[4:]
    assert result["data"]["reference"] == ctx.read_session(sid)["reference"] == [None, refs[2]]
    before = ctx.snapshot()
    assert ctx.request("DELETE", f"{path}/b").json()["code"] != 0
    assert ctx.snapshot() == before

    with ctx.runtime["engine"].begin() as conn:
        conn.execute(sa.update(Conversation).where(Conversation.id == sid).values(message=messages + turns[2:4]))
    before = ctx.snapshot()
    assert ctx.request("DELETE", f"{path}/b").json()["code"] != 0
    assert ctx.request("PUT", f"{path}/b/feedback", json={"thumbup": False}).json()["code"] != 0
    assert ctx.snapshot() == before and len(calls) == 3


def test_mcp_chat_discovery_only_returns_visible_metadata(rest_chat_contract: RestChatContract) -> None:
    import asyncio
    import importlib.util
    from pathlib import Path

    ctx = rest_chat_contract
    own = [ctx.create_chat(credential="api_key", name=f"catalog-{i}") for i in range(3)]
    other = ctx.create_chat(credential="jwt", name="another tenant")
    before = ctx.snapshot()
    spec = importlib.util.spec_from_file_location("chat_consumer_mcp_server", Path(__file__).resolve().parents[2] / "mcp/server/server.py")
    assert spec is not None and spec.loader is not None
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)

    async def inspect() -> None:
        connector = server.MultiRAGConnector(ctx.runtime["base"])
        try:
            for page in (1, 2, 3):
                rows = await connector.list_chats(api_key=ctx.runtime["api_key"], page=page, page_size=2, orderby="name", desc=False)
                assert [row.id for row in rows] == [chat["id"] for chat in own[2 * (page - 1) : 2 * page]]
                assert all(set(row.model_dump()) == {"id", "name", "description"} for row in rows)
            rows = await connector.list_chats(api_key=ctx.runtime["jwt"])
            assert [row.id for row in rows] == [other["id"]]
            with pytest.raises(server.ToolError):
                await connector.list_chats(api_key="invalid")
        finally:
            await connector.close()

    asyncio.run(inspect())
    assert ctx.snapshot() == before


def test_concurrent_chat_list_and_bound_dataset_deletion(rest_chat_contract: RestChatContract, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.apps.services import dataset_api_service
    from api.db.db_models import Knowledgebase

    ctx = rest_chat_contract

    @contextmanager
    def scratch_db() -> Iterator[Session]:
        with Session(ctx.runtime["engine"]) as db:
            yield db

    monkeypatch.setattr(dataset_api_service, "db_connection", scratch_db)
    identifiers = {ctx.create_chat(name=f"list-{index}")["id"] for index in range(5)}
    before = ctx.snapshot()

    def read(_: int) -> set[str]:
        response = ctx.request("GET", "/chats")
        assert response.status_code == 200 and response.json()["code"] == 0, response.text
        data = response.json()["data"]
        assert data["total"] == len(data["chats"]) == 5
        return {c["id"] for c in data["chats"]}

    with ThreadPoolExecutor(max_workers=5) as pool:
        assert list(pool.map(read, range(10))) == [identifiers] * 10
    assert ctx.snapshot() == before
    dataset = ctx.datasets["parsed"]
    chat = ctx.create_chat(name="bound-before-delete", dataset_ids=[dataset])
    assert chat["dataset_ids"] == [dataset] and chat["kb_names"] == ["parsed"]
    removed = ctx.request("DELETE", "/datasets", json={"ids": [dataset]})
    assert removed.status_code == 200 and removed.json()["code"] == 0, removed.text
    with Session(ctx.runtime["engine"]) as db:
        assert db.get(Knowledgebase, dataset) is None
        assert db.get(Knowledgebase, ctx.datasets["unparsed"]) is not None
    response = ctx.request("GET", "/chats", params={"keywords": chat["name"]})
    assert response.status_code == 200 and response.json()["code"] == 0, response.text
    assert response.json()["data"]["total"] == 1
    (listed,) = response.json()["data"]["chats"]
    assert listed["id"] == chat["id"] and listed["dataset_ids"] == [] and listed["kb_names"] == []
    assert ctx.read_chat(chat["id"])["status"] == "1"


def test_put_dataset_and_icon_roundtrip_with_model_and_prompt_settings(rest_chat_contract: RestChatContract) -> None:
    ctx = rest_chat_contract
    dataset = ctx.datasets["parsed"]
    icon = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    chat = ctx.create_chat(name="before", llm_setting={"temperature": 0, "top_p": 1, "max_token": 1024})
    assert chat["llm_setting"] == {"temperature": 0, "top_p": 1, "max_token": 1024}
    settings = {"temperature": 1, "top_p": 0, "max_token": 0, "presence_penalty": -1, "frequency_penalty": 0}
    prompt = {"system": "Use {knowledge}", "parameters": [{"key": "knowledge", "optional": True}], "empty_response": "", "prologue": "Welcome", "quote": False}
    fields = {"name": "renamed", "icon": icon, "dataset_ids": [dataset], "llm_setting": settings, "prompt_config": prompt, "similarity_threshold": 0, "vector_similarity_weight": 1, "top_n": 1}
    path = f"/chats/{chat['id']}"
    for selected in ([dataset], []):
        fields["dataset_ids"] = selected
        updated = ctx.request("PUT", path, json=fields)
        assert updated.status_code == 200 and updated.json()["code"] == 0, updated.text
        read = ctx.request("GET", path)
        assert read.status_code == 200 and read.json()["code"] == 0, read.text
        data, row = read.json()["data"], ctx.read_chat(chat["id"])
        for key, expected in fields.items():
            assert data[key] == expected and row["kb_ids" if key == "dataset_ids" else key] == expected, key
        assert data["kb_names"] == (["parsed"] if selected else [])
        assert data["llm_id"] == ctx.model_id("chat")


def test_chat_explicit_zero_name_scope_and_failures(rest_chat_contract: RestChatContract) -> None:
    ctx = rest_chat_contract
    zero = {"top_n": 0, "similarity_threshold": 0, "vector_similarity_weight": 0, "do_refer": "0"}
    defaults = {"top_n": 6, "top_k": 1024, "similarity_threshold": 0.1, "vector_similarity_weight": 0.3, "do_refer": "1"}
    created = ctx.create_chat(name="case name", **{**zero, "do_refer": False})
    other = ctx.create_chat(name="next")
    foreign = ctx.create_chat(credential="api_key", name="CASE NAME")
    for row, expected in ((created, zero), (other, defaults), (foreign, defaults)):
        target = f"/chats/{row['id']}"
        credential = "api_key" if row is foreign else "jwt"
        read = ctx.request("GET", target, credential=credential).json()["data"]
        for source in (row, read, ctx.read_chat(row["id"])):
            for key, value in expected.items():
                if isinstance(value, float):
                    assert source[key] == pytest.approx(value)
                else:
                    assert source[key] == value
    items = ctx.request("GET", "/chats").json()["data"]
    assert items["total"] == 2 and {item["id"] for item in items["chats"]} == {created["id"], other["id"]}
    row = next(item for item in items["chats"] if item["id"] == created["id"])
    assert all(row[key] == value for key, value in zero.items())

    path = f"/chats/{other['id']}"
    before = ctx.snapshot()
    for method, payload, message in (
        ("POST", {}, "`name` is required"),
        ("POST", {"name": 17}, "chat name must be a string"),
        ("POST", {"name": "名" * 86}, "chat name length is 258 which is larger than 255"),
        ("PUT", {"name": 17}, "chat name must be a string"),
        ("PATCH", {"name": "名" * 86}, "chat name length is 258 which is larger than 255"),
        ("POST", {"name": "CASE NAME"}, "duplicated chat name in creating chat"),
        ("POST", {"name": "x", "tenant_id": "foreign"}, "`tenant_id` must not be provided"),
        ("POST", {"name": "x", "prompt_config": None}, "`prompt_config` should be an object"),
        ("PUT", {"name": "CASE NAME"}, "duplicated chat name"),
        ("PATCH", {"name": "Case Name "}, "duplicated chat name"),
        ("PUT", {"tenant_id": "foreign", "name": "unwritten"}, "`tenant_id` must not be provided"),
        ("PUT", {"prompt_config": None}, "`prompt_config` should be an object"),
        ("PATCH", {"meta_data_filter": []}, "`meta_data_filter` should be an object"),
        ("PATCH", {"name": " "}, "`name` cannot be empty"),
        ("POST", {"name": "x", "top_n": -1}, "Invalid top_n"),
        ("PATCH", {"top_n": 1.5}, "Invalid top_n"),
        ("PUT", {"top_k": 0}, "`top_k` must be an integer between 1 and 2048."),
        ("PATCH", {"do_refer": "yes"}, "Invalid do_refer"),
    ):
        failed = ctx.request(method, "/chats" if method == "POST" else path, json=payload).json()
        assert failed["code"] == RetCode.DATA_ERROR and failed["message"] == message, failed
    for method in ("GET", "PUT", "PATCH", "DELETE"):
        rejected = ctx.request(method, path, credential="api_key", json={"name": "other"}).json()
        assert rejected["code"] == RetCode.AUTHENTICATION_ERROR and rejected["message"] == "no authorization" and rejected["data"] is False
    assert ctx.snapshot() == before

    response = ctx.request("PUT", path, json={"name": " NEXT ", **zero}).json()
    assert response["code"] == 0 and response["data"]["name"] == "NEXT"
    response = ctx.request("PATCH", path, json={"name": None, "tenant_id": "foreign", "do_refer": 0}).json()
    assert response["code"] == 0 and response["data"]["name"] == "NEXT"
    row = ctx.read_chat(other["id"])
    assert row["tenant_id"] == other["tenant_id"] and all(row[key] == value for key, value in zero.items())
    assert ctx.request("DELETE", path).json()["code"] == 0
    assert ctx.create_chat(name="Next")["id"] != other["id"]


def test_concurrent_chat_names_are_reserved_per_active_tenant(rest_chat_contract: RestChatContract) -> None:
    ctx = rest_chat_contract
    path = f"/chats/{ctx.create_chat(name='initial')['id']}"

    def save(index: int) -> dict[str, Any]:
        method, target = ("POST", "/chats") if index % 2 else ("PATCH", path)
        return ctx.request(method, target, json={"name": "Name" if index % 2 else "NAME"}).json()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(save, range(2)))
    assert sorted(body["code"] for body in results) == [0, RetCode.DATA_ERROR], results
    assert sum(row["name"].lower() == "name" for row in ctx.snapshot()["chats"]) == 1


@pytest.mark.parametrize("credential", ["jwt", "api_key"])
def test_created_prompt_parameters_include_server_date_once(rest_chat_contract: RestChatContract, credential: str) -> None:
    ctx = rest_chat_contract
    saved = {"key": "date", "optional": False, "label": "Server date"}
    topic = {"key": "topic", "optional": True}
    date = {"key": "date", "optional": True}
    for idx, (with_dataset, params, want) in enumerate(
        [(False, [], [date]), (True, [], [{"key": "knowledge", "optional": False}, date]), (False, [topic], [topic, date]), (False, [topic, saved], [topic, saved])]
    ):
        datasets = [ctx.datasets["foreign" if credential == "api_key" else "parsed"]] if with_dataset else []
        chat = ctx.create_chat(credential=credential, name=f"Template {idx}", dataset_ids=datasets, prompt_config={"parameters": params, "system": "{knowledge} / {date}"})
        assert chat["prompt_config"]["parameters"] == want
        assert ctx.read_chat(chat["id"])["prompt_config"] == chat["prompt_config"]
        assert ctx.request("GET", "/chats/" + chat["id"], credential=credential).json()["data"]["prompt_config"] == chat["prompt_config"]
