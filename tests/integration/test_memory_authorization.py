"""Authenticated registered Memory routes, scratch SQL, real message store/Redis.

Only the external embedding model is controlled; no authorization/storage stubs.
"""

import json
import os
import subprocess
import threading
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.apps.services import memory_context_service
from api.db.db_models import Memory, Task, Tenant, UserTenant
from api.db.memory_revision_models import MemorySourceState
from api.db.memory_writer_models import MemoryWriterAdmission
from api.db.model_contract import parse_model_id
from api.db.services.llm_service import LLMBundle
from api.db.services.tenant_llm_service import TenantLLMService
from common import settings
from common.constants import RetCode
from core.utils.redis_conn import REDIS_CONN
from memory.services.messages import MessageService, index_name
from tests.support.agent_update_release import release_api as release_api
from tests.support.memory_authorization import FixedEmbedding, insert_read_messages
from tests.support.memory_authorization import memory_api as memory_api
from tests.support.registered_model import register_model
from tests.support.web_consumer import pinned_web_checkout, tsx_runner


class FixedContextEmbedding:
    """Control only the provider; model authorization and bundle lifecycle stay real."""

    def encode_queries(self, text: str) -> tuple[list[float], int]:
        return [1.0, 0.0], 0


def request(env: dict[str, Any], method: str, path: str, *, actor: int = 1, **kwargs: Any) -> Any:
    response = env["client"].request(method, env["base"] + "/api/v1" + path, headers={"Authorization": f"Bearer {env['jwts'][actor]}"}, timeout=30, **kwargs)
    assert response.status_code == 200, response.status_code
    return response.json()


def adopt_source_for_management(env: dict[str, Any], memory_id: str, source_id: int = 900) -> None:
    source = request(env, "GET", f"/memories/{memory_id}/sources/{source_id}/state")["data"]
    registered = request(env, "POST", f"/memories/{memory_id}/sources/{source_id}/adoptions", json={"operation_id": f"manage-source-{source_id}", "expected_content_sha256": source["content_sha256"]})
    assert registered["retcode"] == 0


def snapshot(env: dict[str, Any]) -> Any:
    with Session(env["engine"]) as db:
        rows = [m.to_dict() for m in db.scalars(sa.select(Memory).where(Memory.id.in_(list(env["memories"].values()))).order_by(Memory.id))]
        tasks = [t.to_dict() for t in db.scalars(sa.select(Task).where(Task.doc_id.in_(list(env["memories"].values()))))]
    messages = {key: MessageService.get_by_message_id(mid, 900, env["tenants"][key]) for key, mid in env["memories"].items()}
    redis = REDIS_CONN.REDIS
    return rows, tasks, messages, redis.xrange(env["queue"]), redis.get(f"{env['queue']}:memory"), redis.get(env["counter"]), {mid: redis.get(mid) for mid in env["memories"].values()}


def fixed_context_embedding(monkeypatch: pytest.MonkeyPatch) -> None:
    def model(cls: type[TenantLLMService], config: dict[str, Any], lang: str = "Chinese", **kwargs: Any) -> FixedContextEmbedding:
        assert config["mdl_type"] == "embedding" and config["tenant_id"]
        assert parse_model_id(config["id"]) is not None
        return FixedContextEmbedding()

    monkeypatch.setattr(TenantLLMService, "model_instance_from_config", classmethod(model))


def test_optional_reads_enforce_real_auth_and_have_no_write_effects(memory_api: dict[str, Any]) -> None:
    env = memory_api
    before = snapshot(env)
    for key in ("private", "foreign"):
        mid = env["memories"][key]
        for method, path, body in [
            ("GET", f"/memories/{mid}/capabilities", None),
            ("GET", f"/memories/{mid}/messages", None),
            ("GET", f"/memories/{mid}/sources/900", None),
            ("POST", f"/memories/{mid}/context", {"query": "private data"}),
        ]:
            response = env["client"].request(method, env["base"] + "/api/v1" + path, headers={"Authorization": f"Bearer {env['jwts'][1]}"}, **({"json": body} if body else {}), timeout=30)
            assert response.status_code == 404 and response.json()["data"] is False, response.text
        assert request(env, "GET", f"/messages/search?memory_id={mid}&query=private&include_sources=true")["data"] == []
    assert snapshot(env) == before


def test_recent_page_exact_filters_ties_and_change_detection(memory_api: dict[str, Any]) -> None:
    env, mid = memory_api, memory_api["memories"]["personal"]
    insert_read_messages(env, [{"message_id": 910}, {"message_id": 911}, {"message_id": 912, "user_id": "other"}, {"message_id": 913, "status": False}])
    path = f"/memories/{mid}/messages?message_type=semantic&user_id=subject&status=true&limit=1"
    first = request(env, "GET", path)["data"]
    assert [int(message["message_id"]) for message in first["messages"]] == [911]
    second = request(env, "GET", path, params={"cursor": first["next_cursor"]})["data"]
    assert [int(message["message_id"]) for message in second["messages"]] == [910]
    assert second["next_cursor"] is None
    disabled = request(env, "GET", f"/messages?memory_id={mid}&message_type=semantic&user_id=subject&status=false")["data"]
    assert [int(message["message_id"]) for message in disabled] == [913]
    insert_read_messages(env, [{"message_id": 914}])
    changed = env["client"].get(env["base"] + "/api/v1" + path, params={"cursor": first["next_cursor"]}, headers={"Authorization": f"Bearer {env['jwts'][1]}"}, timeout=30)
    capabilities = request(env, "GET", f"/memories/{mid}/capabilities")["data"]["recent_messages"]
    if capabilities["pagination"] == "bounded_scan_cursor":
        assert changed.status_code == 409 and changed.json()["retcode"] == 409
    else:
        assert capabilities["pagination"] == "live_seek_cursor"
        assert changed.status_code == 200
        assert [int(message["message_id"]) for message in changed.json()["data"]["messages"]] == [910]
    assert request(env, "PUT", f"/messages/{mid}:911", json={"status": False})["retcode"] == 0
    stale_boundary = env["client"].get(env["base"] + "/api/v1" + path, params={"cursor": first["next_cursor"]}, headers={"Authorization": f"Bearer {env['jwts'][1]}"}, timeout=30)
    assert stale_boundary.status_code == 409


def test_source_excerpt_hash_scope_and_membership_readback(memory_api: dict[str, Any]) -> None:
    env, mid = memory_api, memory_api["memories"]["team"]
    path = f"/memories/{mid}/sources/900"
    first = request(env, "GET", path + "?limit=2")["data"]
    assert first["state"] == "available" and first["excerpt"] == "te"
    second = request(env, "GET", path, params={"offset": first["next_offset"], "content_sha256": first["content_sha256"]})["data"]
    assert first["excerpt"] + second["excerpt"] == "team"
    assert MessageService.update_message({"message_id": 900}, {"content": "changed source"}, env["tenants"]["team"], mid)
    changed = env["client"].get(env["base"] + "/api/v1" + path, params={"content_sha256": first["content_sha256"]}, headers={"Authorization": f"Bearer {env['jwts'][1]}"}, timeout=30)
    assert changed.status_code == 409
    with Session(env["engine"]) as db:
        db.execute(sa.update(UserTenant).where(UserTenant.user_id == env["owners"][1], UserTenant.tenant_id == env["owners"][0]).values(status="0"))
        db.commit()
    denied = env["client"].get(env["base"] + "/api/v1" + path, headers={"Authorization": f"Bearer {env['jwts'][1]}"}, timeout=30)
    assert denied.status_code == 404 and "changed source" not in denied.text


def test_query_context_source_state_budget_and_read_only_storage(memory_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from common.token_utils import num_tokens_from_string
    from memory.services.context import serialize_query_context

    env, mid = memory_api, memory_api["memories"]["personal"]
    fixed_context_embedding(monkeypatch)
    insert_read_messages(env, [{}, {"message_id": 911, "source_id": 9999, "content": "Unsupported statement"}, {"message_id": 912, "user_id": "other", "content": "Wrong subject"}])
    before = snapshot(env)
    body = {"query": "decision", "budget_tokens": 1024, "candidate_limit": 20, "user_id": "subject"}
    data = request(env, "POST", f"/memories/{mid}/context", json=body)["data"]
    assert data["source_snapshot_only"] is True
    assert num_tokens_from_string(serialize_query_context(data)) <= data["usage"]["estimated_tokens"] <= 1024
    selected = {int(item["message_id"]): item for item in data["items"]}
    assert 910 in selected and 911 not in selected and 912 not in selected
    assert selected[910]["source"]["state"] == "available"
    assert selected[910]["source"]["verification"] == "provenance_only"
    assert selected[910]["role_status"] == "legacy_role_unknown"
    assert snapshot(env) == before
    adopt_source_for_management(env, mid)
    assert request(env, "PUT", f"/messages/{mid}:900", json={"status": False})["retcode"] == 0
    after_disable = request(env, "POST", f"/memories/{mid}/context", json=body)["data"]
    assert after_disable["items"] == []
    # The durable source gate excludes its children before candidate top_n.
    # Resolver counts describe the remaining candidates, not all excluded rows.
    with Session(env["engine"]) as db:
        assert db.get(MemorySourceState, (mid, 900)).state == "inactive"


def test_query_context_exact_empty_scope_precedes_candidate_limit(memory_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env, mid = memory_api, memory_api["memories"]["personal"]
    fixed_context_embedding(monkeypatch)
    insert_read_messages(
        env,
        [
            {"message_id": 901, "message_type": "raw", "source_id": 0, "user_id": "", "agent_id": "", "session_id": "", "content": "Unattributed receipt"},
            {"message_id": 911, "source_id": 901, "user_id": "", "agent_id": "", "session_id": "", "content": "Unattributed decision"},
            {"message_id": 912, "content": "Another subject's competing decision"},
        ],
    )
    data = request(
        env,
        "POST",
        f"/memories/{mid}/context",
        json={"query": "decision", "candidate_limit": 1, "max_items": 1, "user_id": "", "agent_id": "", "session_id": "", "budget_tokens": 1024},
    )["data"]
    assert len(data["items"]) == 1
    assert all(data["items"][0][field] == "" for field in ("user_id", "agent_id", "session_id"))


def test_query_context_returns_sql_connection_before_embedding(memory_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env, mid = memory_api, memory_api["memories"]["personal"]
    fixed_context_embedding(monkeypatch)
    sessions: list[AsyncSession] = []
    build = memory_context_service.query_context
    calls: list[str] = []
    loop_threads: list[int] = []
    factory = TenantLLMService.model_instance_from_config
    get_vector = memory_context_service.get_vector

    async def capture(db: AsyncSession, *args: Any, **kwargs: Any) -> dict[str, Any]:
        sessions.append(db)
        loop_threads.append(threading.get_ident())
        return await build(db, *args, **kwargs)

    def construct(cls: type[TenantLLMService], config: dict[str, Any], lang: str = "Chinese", **kwargs: Any) -> FixedContextEmbedding:
        assert sessions and not sessions[-1].in_transaction()
        assert threading.get_ident() != loop_threads[-1]
        calls.append("construct")
        return factory(config, lang=lang, **kwargs)

    def vector(query: str, bundle: LLMBundle, **kwargs: Any) -> Any:
        assert bundle.db is None
        return get_vector(query, bundle, **kwargs)

    def encode(model: FixedContextEmbedding, query: str) -> tuple[list[float], int]:
        assert sessions and not sessions[-1].in_transaction()
        calls.append(query)
        return [1.0, 0.0], 0

    monkeypatch.setattr(memory_context_service, "query_context", capture)
    monkeypatch.setattr(TenantLLMService, "model_instance_from_config", classmethod(construct))
    monkeypatch.setattr(memory_context_service, "get_vector", vector)
    monkeypatch.setattr(FixedContextEmbedding, "encode_queries", encode)
    assert request(env, "POST", f"/memories/{mid}/context", json={"query": "connection ownership"})["retcode"] == 0
    assert calls == ["construct", "connection ownership"]


def test_query_context_storage_schema_failure_returns_500_without_writes(memory_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """A real Milvus field/dimension rejection must not become an empty success."""
    env, mid = memory_api, memory_api["memories"]["personal"]
    fixed_context_embedding(monkeypatch)
    monkeypatch.setattr(FixedContextEmbedding, "encode_queries", lambda self, query: ([1.0, 0.0, 0.0], 0))
    before = snapshot(env)
    response = env["client"].post(env["base"] + f"/api/v1/memories/{mid}/context", json={"query": "dimension mismatch"}, headers={"Authorization": f"Bearer {env['jwts'][1]}"}, timeout=30)
    assert response.status_code == 500 and response.json()["retcode"] == int(RetCode.SERVER_ERROR), response.text
    assert response.json()["data"] is False
    assert snapshot(env) == before


def test_blank_memory_names_are_argument_errors_without_writes(memory_api: dict[str, Any]) -> None:
    env = memory_api
    blank = {"name": " \t\u3000"}
    initial = snapshot(env)
    create = dict(blank, memory_type=["raw"], embd_id=env["model_ids"]["member-embedding"], llm_id=env["model_ids"]["member-chat"])
    # Creation requires a non-empty name in the request schema. The partial
    # update accepts a string and reports a domain error after trimming.
    response = env["client"].post(env["base"] + "/api/v1/memories", headers={"Authorization": f"Bearer {env['jwts'][1]}"}, json=create, timeout=30)
    assert response.status_code == 422
    assert snapshot(env) == initial
    result = request(env, "PUT", f"/memories/{env['memories']['personal']}", json=blank)
    assert result["retcode"] == RetCode.ARGUMENT_ERROR
    assert "cannot be empty" in result["retmsg"]
    assert snapshot(env) == initial


def test_memory_list_orders_creation_before_pagination(memory_api: dict[str, Any]) -> None:
    env, mids = memory_api, memory_api["memories"]
    first, second = sorted((mids["team"], mids["personal"]))
    stamp = 1_700_000_000_000
    for second_created, expected in [(stamp - 1, [first, second]), (stamp, [second, first]), (None, [first, second])]:
        with env["engine"].begin() as writer:
            writer.execute(sa.update(Memory).where(Memory.id == first).values(create_time=stamp, update_time=stamp))
            writer.execute(sa.update(Memory).where(Memory.id == second).values(create_time=second_created, update_time=stamp + 1))
        pages = [request(env, "GET", f"/memories?page_size=1&page={page}")["data"] for page in (1, 2, 3)]
        assert [page["total_count"] for page in pages] == [2, 2, 2]
        assert [row["id"] for page in pages for row in page["memory_list"]] == expected
        assert pages[2]["memory_list"] == []
        with Session(env["engine"]) as reader:
            assert reader.scalar(sa.select(Memory.create_time).where(Memory.id == second)) == second_created
        older = expected[-1]
        change = {"name": f"renamed-{second_created}", "description": f"edited-{second_created}"}
        result = request(env, "PUT", f"/memories/{older}", json=change)
        assert result["retcode"] == 0
        with Session(env["engine"]) as reader:
            saved = reader.get(Memory, older)
            assert saved is not None and saved.name == change["name"] and saved.description == change["description"]
            assert saved.update_time > stamp + 1
        refreshed = [request(env, "GET", f"/memories?page_size=1&page={page}")["data"] for page in (1, 2)]
        assert [page["memory_list"][0]["id"] for page in refreshed] == expected


def test_visible_count_filters_and_pages(memory_api: dict[str, Any]) -> None:
    env, mids = memory_api, memory_api["memories"]
    for filters in ["", f"&tenant_id={env['owners'][0]},{env['owners'][1]},{env['owners'][2]}", f"&owner_ids={','.join(env['owners'])}"]:
        result = request(env, "GET", "/memories?page_size=1" + filters)["data"]
        assert result["total_count"] == 2 and len(result["memory_list"]) == 1
        second = request(env, "GET", "/memories?page_size=1&page=2" + filters)["data"]
        assert {result["memory_list"][0]["id"], second["memory_list"][0]["id"]} == {mids["team"], mids["personal"]}
    for filters in [f"tenant_id={env['owners'][2]}", f"owner_ids={env['owners'][2]}", f"tenant_id={env['owners'][0]}&owner_ids={env['owners'][1]}", "owner_ids="]:
        assert request(env, "GET", "/memories?" + filters)["data"] == {"memory_list": [], "total_count": 0}
    assert request(env, "GET", "/memories", actor=0)["data"]["total_count"] == 2
    owner = env["owners"][0]
    with env["engine"].begin() as db:
        db.execute(sa.update(Tenant).where(Tenant.id == owner).values(status="0"))
    try:
        assert request(env, "GET", f"/memories?tenant_id={owner}")["data"] == {"memory_list": [], "total_count": 0}
        assert request(env, "GET", "/memories")["data"]["total_count"] == 1
    finally:
        with env["engine"].begin() as db:
            db.execute(sa.update(Tenant).where(Tenant.id == owner).values(status="1"))


@pytest.mark.parametrize("key", ["private", "foreign"])
def test_denied_direct_and_mixed_writes_have_zero_effect(memory_api: dict[str, Any], key: str) -> None:
    env, mid = memory_api, memory_api["memories"][key]
    before = snapshot(env)
    for method, path, body in [
        ("GET", f"/memories/{mid}/config", None),
        ("GET", f"/memories/{mid}", None),
        ("PUT", f"/memories/{mid}", {"description": "unauthorized"}),
        ("DELETE", f"/memories/{mid}", None),
        ("GET", f"/messages/{mid}:900/content", None),
        ("DELETE", f"/messages/{mid}:900", None),
        ("PUT", f"/messages/{mid}:900", {"status": False}),
    ]:
        response = request(env, method, path, **({"json": body} if body is not None else {}))
        assert response["retcode"] != 0 and response["data"] is False
    for ids in [[mid], [env["memories"]["personal"], mid]]:
        assert request(env, "POST", "/messages", json={"memory_id": ids, "agent_id": "a", "session_id": "s", "user_input": "denied", "agent_response": "denied"})["retcode"] != 0
    assert request(env, "GET", f"/messages?memory_id={mid}")["data"] == []
    assert request(env, "GET", f"/messages/search?memory_id={mid}&query=test")["data"] == []
    assert snapshot(env) == before


def test_team_and_personal_messages_real_readback(memory_api: dict[str, Any]) -> None:
    env, mids = memory_api, memory_api["memories"]
    mixed = ",".join(mids.values())
    assert {m["memory_id"] for m in request(env, "GET", f"/messages?memory_id={mixed}")["data"]} == {mids["team"], mids["personal"]}
    assert {m["memory_id"] for m in request(env, "GET", f"/messages/search?memory_id={mixed}&query=personal&similarity_threshold=0")["data"]} == {mids["team"], mids["personal"]}
    for key in ["team", "personal"]:
        mid = mids[key]
        assert request(env, "GET", f"/memories/{mid}/config")["retcode"] == 0
        assert request(env, "GET", f"/memories/{mid}")["data"]["messages"]["total_count"] == 1
        assert request(env, "GET", f"/messages/{mid}:900/content")["data"]["content"] == key
        assert request(env, "PUT", f"/memories/{mid}", json={"description": "authorized"})["retcode"] == 0
        with Session(env["engine"]) as db:
            assert db.get(Memory, mid).description == "authorized"
        unchanged = request(env, "PUT", f"/messages/{mid}:900", json={"status": False})
        assert unchanged["retcode"] != 0 and unchanged["data"] is False
        assert MessageService.get_by_message_id(mid, 900, env["tenants"][key])["status"]
        adopt_source_for_management(env, mid)
        assert request(env, "PUT", f"/messages/{mid}:900", json={"status": False})["retcode"] == 0
        assert MessageService.get_by_message_id(mid, 900, env["tenants"][key]) is None
        assert request(env, "DELETE", f"/messages/{mid}:900")["retcode"] == 0
        assert MessageService.get_by_message_id(mid, 900, env["tenants"][key]) is None
        with Session(env["engine"]) as db:
            assert db.get(MemorySourceState, (mid, 900)).state == "forgotten"
    mid = mids["personal"]
    assert request(env, "POST", "/messages", json={"memory_id": [mid, mid], "agent_id": "a", "session_id": "new", "user_input": "hello", "agent_response": "world"})["retcode"] == 0
    with Session(env["engine"]) as db:
        assert list(db.scalars(sa.select(Task).where(Task.doc_id == mid))) == []
        append = db.scalar(sa.select(MemoryWriterAdmission).where(MemoryWriterAdmission.memory_id == mid, MemoryWriterAdmission.kind == "append_raw"))
        assert append is not None and append.publication_state == "ready" and len(append.message_ids) == 1
        raw_id = append.message_ids[0]
    assert raw_id > 0
    assert int(REDIS_CONN.REDIS.get(env["counter"])) == raw_id
    assert "hello" in MessageService.get_by_message_id(mid, raw_id, env["tenants"]["personal"])["content"]
    assert REDIS_CONN.REDIS.xlen(env["queue"]) == 0
    assert request(env, "DELETE", f"/memories/{mid}")["retcode"] == 0
    with Session(env["engine"]) as db:
        assert db.get(Memory, mid) is None
    assert request(env, "GET", f"/messages?memory_id={mid}")["data"] == []
    assert not settings.msgStoreConn.index_exists_strict(index_name(env["tenants"]["personal"]), mid)


def test_membership_state_readback(memory_api: dict[str, Any]) -> None:
    env = memory_api
    for role, status, allowed in [("owner", "1", True), ("admin", "1", True), ("normal", "1", True), ("invite", "1", False), ("normal", "0", False)]:
        with Session(env["engine"]) as db:
            db.execute(sa.update(UserTenant).where(UserTenant.user_id == env["owners"][1], UserTenant.tenant_id == env["owners"][0]).values(role=role, status=status))
            db.commit()
        mid = env["memories"]["team"]
        before = snapshot(env)
        assert (request(env, "GET", f"/memories/{mid}/config")["retcode"] == 0) is allowed
        assert request(env, "GET", "/memories")["data"]["total_count"] == (2 if allowed else 1)
        assert snapshot(env) == before


def test_team_permission_change_requires_the_memory_owner(memory_api: dict[str, Any]) -> None:
    env = memory_api
    mid, owner, member = env["memories"]["team"], env["owners"][0], env["owners"][1]
    path = f"/memories/{mid}"
    for role in ("normal", "admin", "owner"):
        with Session(env["engine"]) as db:
            db.execute(sa.update(UserTenant).where(UserTenant.user_id == member, UserTenant.tenant_id == owner).values(role=role))
            db.commit()
        before = snapshot(env)
        denied = request(env, "PUT", path, json={"permissions": "me", "name": "forbidden", "llm_id": env["model_ids"]["member-chat"]})
        assert denied["retcode"] == RetCode.FORBIDDEN and denied["data"] is False
        assert snapshot(env) == before
        for invalid in ("", "  ", "unknown", None):
            invalid_result = request(env, "PUT", path, json={"permissions": invalid, "description": "forbidden"})
            assert invalid_result["retcode"] == RetCode.ARGUMENT_ERROR
        assert snapshot(env) == before
        assert request(env, "PUT", path, json={"permissions": " TEAM ", "description": role})["retcode"] == 0
        with Session(env["engine"]) as db:
            row = db.get(Memory, mid)
            assert (row.permissions, row.description, row.tenant_id) == ("team", role, owner)

    with Session(env["engine"]) as db:
        db.execute(sa.update(Tenant).where(Tenant.id == owner).values(status="0"))
        db.commit()
    try:
        before = snapshot(env)
        assert request(env, "PUT", path, json={"description": "forbidden"})["retcode"] == RetCode.NOT_FOUND
        assert request(env, "GET", path + "/config")["retcode"] == RetCode.NOT_FOUND
        assert snapshot(env) == before
    finally:
        with Session(env["engine"]) as db:
            db.execute(sa.update(Tenant).where(Tenant.id == owner).values(status="1"))
            db.commit()

    renamed = request(env, "PUT", path, json={"name": "private"})
    assert renamed["retcode"] == 0 and renamed["data"]["name"] == "private(1)"
    assert request(env, "PUT", path, json={"permissions": " Me "}, actor=0)["retcode"] == 0
    with Session(env["engine"]) as reader:
        assert reader.get(Memory, mid).permissions == "me"
    before = snapshot(env)
    assert request(env, "PUT", path, json={"description": "forbidden"})["retcode"] == RetCode.NOT_FOUND
    assert snapshot(env) == before


def test_memory_selector_shares_retrieval_space_and_distinguishes_quantization(memory_api: dict[str, Any]) -> None:
    from api.db.db_models import TenantModel
    from api.db.services.knowledgebase_service import embedding_space_keys

    env = memory_api
    team, personal = env["memories"]["team"], env["memories"]["personal"]

    def visible() -> dict[str, str]:
        data = request(env, "GET", "/memories")["data"]
        assert data["total_count"] == 2
        rows = data["memory_list"]
        assert len({row["embd_id"] for row in rows}) == 2
        assert {row["id"] for row in rows} == {team, personal}
        listed = {row["id"]: row for row in rows}
        assert listed[personal]["llm_id"] == "auth-chat@fixture@controlled"
        assert listed[personal]["embd_id"].endswith("@fixture@controlled")
        assert listed[team]["llm_id"] == env["model_ids"]["owner-chat"]
        assert listed[team]["embd_id"] == env["model_ids"]["owner-embedding"]
        with Session(env["engine"]) as db:
            keys = embedding_space_keys(db, [(row["tenant_id"], row["tenant_embd_id"], row["embd_id"]) for row in rows])
        assert len(keys) == len({row["embedding_space"] for row in rows})
        assert all(len(row["embedding_space"]) == 64 for row in rows)
        return {row["id"]: row["embedding_space"] for row in rows}

    same = visible()
    assert same[team] == same[personal]
    with Session(env["engine"]) as db:
        db.execute(sa.update(TenantModel).where(TenantModel.id == env["model_ids"]["member-embedding"]).values(model_name="auth-embedding@q4"))
        db.commit()
    different = visible()
    assert different[team] == same[team] != different[personal]
    with Session(env["engine"]) as db:
        saved = db.get(Memory, personal)
        assert saved and saved.llm_id == env["model_ids"]["member-chat"] and saved.embd_id == env["model_ids"]["member-embedding"]
        saved.tenant_llm_id = env["model_ids"]["member-embedding"]
        saved.tenant_embd_id = env["model_ids"]["foreign-embedding"]
        db.commit()
    row = next(row for row in request(env, "GET", "/memories")["data"]["memory_list"] if row["id"] == personal)
    assert row["llm_id"] == env["model_ids"]["member-chat"]
    assert row["embd_id"] == env["model_ids"]["member-embedding"]


def test_memory_description_retains_name_and_rename_ignores_other_tenants(memory_api: dict[str, Any]) -> None:
    from api.db.services.memory_service import MemoryService

    env = memory_api
    team, personal = env["memories"]["team"], env["memories"]["personal"]
    for mid, name in [(team, "team"), (personal, "team")]:
        for description in ("first", "again"):
            result = request(env, "PUT", f"/memories/{mid}", json={"name": name, "description": description})
            assert result["retcode"] == 0 and result["data"]["name"] == name
            assert request(env, "GET", f"/memories/{mid}/config")["data"]["name"] == name
            with Session(env["engine"]) as reader:
                row = reader.get(Memory, mid)
                assert row.name == name and row.description == description
    with Session(env["engine"]) as db:
        assert MemoryService.update_memory(db, env["tenants"]["foreign"], team, {"name": "ignored"}) == 0
    assert request(env, "GET", f"/memories/{team}/config")["data"]["name"] == "team"
    for permission in ("me", "team", "me", "team"):
        result = request(env, "PUT", f"/memories/{team}", json={"name": " team ", "permissions": permission}, actor=0)
        assert result["retcode"] == 0 and result["data"]["name"] == "team"
        with Session(env["engine"]) as reader:
            row = reader.get(Memory, team)
            assert row.name == "team" and row.permissions == permission
    with Session(env["engine"]) as db:
        assert MemoryService.update_memory(db, env["owners"][0], team, {"name": " team ", "description": "same name"}) == 1
    with Session(env["engine"]) as db:
        assert db.get(Memory, team).name == "team"
    collision = request(env, "PUT", f"/memories/{team}", json={"name": "private"}, actor=0)
    assert collision["retcode"] == 0 and collision["data"]["name"] == "private(1)"
    assert request(env, "PUT", f"/memories/{team}", json={"name": "private(1)", "description": "edited"}, actor=0)["data"]["name"] == "private(1)"


def test_create_binds_actor_and_config_models_bind_owner(memory_api: dict[str, Any]) -> None:
    env = memory_api
    result = request(
        env,
        "POST",
        "/memories",
        json={"name": "created", "memory_type": ["raw"], "embd_id": env["model_ids"]["member-embedding"], "llm_id": env["model_ids"]["member-chat"], "tenant_id": env["owners"][2]},
    )
    assert result["retcode"] == 0
    mid = result["data"]["id"]
    env["created"].append(mid)
    with Session(env["engine"]) as db:
        row = db.get(Memory, mid)
        assert row.tenant_id == env["owners"][1] and row.permissions == "me"
        assert row.tenant_llm_id == env["model_ids"]["member-chat"]
    team = env["memories"]["team"]
    before = snapshot(env)
    for new_config in [
        {"tenant_llm_id": env["model_ids"]["foreign-chat"]},
        {"tenant_embd_id": env["model_ids"]["foreign-embedding"]},
        {"llm_id": "f" * 32},
        {"embd_id": env["model_ids"]["member-embedding"], "permissions": "TEAM", "name": "must not persist"},
    ]:
        assert request(env, "PUT", f"/memories/{team}", json=new_config)["retcode"] != 0
        assert snapshot(env) == before
    result = request(
        env,
        "PUT",
        f"/memories/{team}",
        json={
            "llm_id": env["model_ids"]["owner-chat"],
            "tenant_llm_id": env["model_ids"]["foreign-chat"],
            "embd_id": env["model_ids"]["owner-embedding"],
            "tenant_embd_id": env["model_ids"]["member-embedding"],
            "permissions": " TEAM ",
            "description": "edited",
        },
    )
    assert result["retcode"] == 0
    with Session(env["engine"]) as db:
        row = db.get(Memory, team)
        assert row.tenant_llm_id == env["model_ids"]["owner-chat"]
        assert row.tenant_embd_id == env["model_ids"]["owner-embedding"]
        assert (row.tenant_id, row.description, row.permissions) == (env["owners"][0], "edited", "team")


def test_memory_model_change_rebinds_to_owning_tenant(memory_api: dict[str, Any]) -> None:
    env = memory_api
    owner = env["owners"][0]
    team = env["memories"]["team"]
    with Session(env["engine"]) as writer, writer.begin():
        model = register_model(writer, tenant_id=owner, provider_name="controlled", model_name="updated-chat", instance_name="second")
        env["model_ids"]["updated-chat"] = model.id
    new_chat = env["model_ids"]["updated-chat"]
    result = request(env, "PUT", f"/memories/{team}", json={"llm_id": new_chat})
    assert result["retcode"] == 0
    with Session(env["engine"]) as reader:
        saved = reader.get(Memory, team)
        assert saved is not None and saved.tenant_id == owner
        assert saved.llm_id == saved.tenant_llm_id == new_chat
        assert saved.tenant_embd_id == env["model_ids"]["owner-embedding"]
    stable = snapshot(env)
    assert request(env, "PUT", f"/memories/{team}", json={"llm_id": new_chat})["retcode"] == 0
    assert snapshot(env) == stable
    for rejected in ("member-chat", "foreign-chat", "owner-embedding"):
        result = request(env, "PUT", f"/memories/{team}", json={"llm_id": env["model_ids"][rejected]})
        assert result["retcode"] == RetCode.ARGUMENT_ERROR
        assert snapshot(env) == stable


def test_shared_memory_embedding_requires_the_owners_default(memory_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = memory_api
    monkeypatch.setenv("COMPOSE_PROFILES", "postgres,tei-cpu")
    monkeypatch.setenv("TEI_MODEL", "shared@v2")
    monkeypatch.setattr(settings, "EMBEDDING_CFG", {"base_url": "http://127.0.0.1:9999", "api_key": "", "max_tokens": 128})
    reference = "shared@v2@Builtin"
    owner, member, _ = env["owners"]
    args = {"name": "Shared", "memory_type": ["raw"], "embd_id": reference, "llm_id": env["model_ids"]["member-chat"]}
    with env["engine"].begin() as db:
        db.execute(sa.update(Tenant).where(Tenant.id == owner).values(embd_id=reference, tenant_embd_id=None))
    before = snapshot(env)
    denied = request(env, "POST", "/memories", json=args)
    assert denied["retcode"] == RetCode.ARGUMENT_ERROR
    assert snapshot(env) == before
    with env["engine"].begin() as db:
        db.execute(sa.update(Tenant).where(Tenant.id == member).values(embd_id=reference, tenant_embd_id=None))
    created = request(env, "POST", "/memories", json=args)
    assert created["retcode"] == 0
    mid = created["data"]["id"]
    env["created"].append(mid)
    registered = env["model_ids"]["member-embedding"]
    for selected, expected in [(reference, None), (registered, registered), (reference, None)]:
        result = request(env, "PUT", f"/memories/{mid}", json={"embd_id": selected})
        assert result["retcode"] == 0
        with Session(env["engine"]) as reader:
            saved = reader.get(Memory, mid)
            assert saved is not None and saved.tenant_id == member
            assert saved.embd_id == selected and saved.tenant_embd_id == expected
            assert saved.tenant_llm_id == args["llm_id"]
    before = snapshot(env)
    monkeypatch.setattr(settings, "EMBEDDING_CFG", {"base_url": ""})
    assert request(env, "POST", "/memories", json=args)["retcode"] == RetCode.ARGUMENT_ERROR
    assert snapshot(env) == before


def test_stale_foreign_model_reference_denied_by_sql(memory_api: dict[str, Any]) -> None:
    from api.db.joint_services.tenant_model_service import get_model_config_by_id

    env = memory_api
    before = snapshot(env)
    with Session(env["engine"]) as db:
        for kind in ["chat", "embedding"]:
            with pytest.raises(LookupError):
                get_model_config_by_id(db, env["model_ids"][f"foreign-{kind}"], tenant_id=env["owners"][0])
    assert snapshot(env) == before


def test_message_attribution_real_auth_storage_queue_and_denials(memory_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Real credential resolution must agree with independently read RAW storage."""
    env = memory_api
    mid = env["memories"]["team"]
    tenant = env["tenants"]["team"]
    calls: list[str] = []
    encode = FixedEmbedding.encode

    def counted_encode(self: FixedEmbedding, texts: list[str]) -> tuple[list[list[float]], int]:
        calls.extend(texts)
        return encode(self, texts)

    monkeypatch.setattr(FixedEmbedding, "encode", counted_encode)
    cases = [
        ({"Authorization": f"Bearer {env['jwts'][1]}", "X-API-Key": env["keys"][0]}, "forged", env["owners"][1]),
        ({"Authorization": f"Bearer {env['jwts'][0]}"}, "forged", env["owners"][0]),
        ({"Authorization": f"Bearer {env['keys'][1]}"}, " external-subject ", " external-subject "),
        ({"Authorization": f"Bearer {env['keys'][0]}"}, "", ""),
        ({"Authorization": f"Bearer {env['keys'][1]}"}, "   ", "   "),
        ({"Authorization": f"Bearer {env['keys'][1]}"}, None, ""),
    ]
    for headers, requested, expected in cases:
        session_id = uuid4().hex
        body = {
            "memory_id": [mid],
            "agent_id": "a",
            "session_id": session_id,
            "user_input": "attribution",
            "agent_response": "verified",
            "auth_via_api_token": True,
            "auth_type": "API",
            "authentication": {"source": "sdk_api_token"},
        }
        if requested is not None:
            body["user_id"] = requested
        response = env["client"].post(env["base"] + "/api/v1/messages", headers=headers, json=body, timeout=30)
        assert response.status_code == 200 and response.json()["retcode"] == 0, response.text
        with Session(env["engine"]) as db:
            assert db.scalar(sa.select(sa.func.count()).select_from(Task).where(Task.doc_id == mid)) == 0
            admissions = list(db.scalars(sa.select(MemoryWriterAdmission).where(MemoryWriterAdmission.memory_id == mid)))
            ids = [identity for admission in admissions for identity in admission.message_ids]
        matched = [MessageService.get_by_message_id(mid, identity, tenant) for identity in ids]
        stored = next(row for row in matched if row is not None and row["session_id"] == session_id)
        assert REDIS_CONN.REDIS.xlen(env["queue"]) == 0
        assert stored["user_id"] == expected
        assert stored["session_id"] == session_id
    assert len(calls) == len(cases)
    before = snapshot(env)
    for headers, ids in [
        ({"Authorization": f"Bearer {env['jwts'][1]}"}, [mid, env["memories"]["private"]]),
        ({"Authorization": f"Bearer {env['keys'][1]}"}, [mid, env["memories"]["foreign"]]),
        ({"Authorization": f"Bearer {env['keys'][2]}"}, [mid]),
        ({"Authorization": "Bearer invalid-token"}, [mid]),
        ({"Authorization": "Bearer invalid.jwt.token", "X-API-Key": env["keys"][0]}, [mid]),
        ({"Authorization": "", "X-API-Key": env["keys"][0]}, [mid]),
    ]:
        response = env["client"].post(
            env["base"] + "/api/v1/messages",
            headers=headers,
            json={"memory_id": ids, "agent_id": "a", "session_id": "denied", "user_input": "no", "agent_response": "no", "user_id": env["owners"][0], "auth_via_api_token": True},
            timeout=30,
        )
        assert response.status_code in {200, 401}
        if response.status_code == 200:
            assert response.json()["retcode"] != 0
        assert snapshot(env) == before
        assert len(calls) == len(cases)


@pytest.mark.external_consumer
def test_web_memory_messages_require_acknowledgement_and_scope(memory_api: dict[str, Any], tmp_path: Path) -> None:
    checkout, _ = pinned_web_checkout()
    env, ids = memory_api, memory_api["memories"]
    script = tmp_path / "memory-messages.mts"
    script.write_text(
        """import assert from 'node:assert/strict'
import { pathToFileURL } from 'node:url'
const input = JSON.parse(process.env.MEMORY_TEST!)
const nativeFetch = globalThis.fetch
globalThis.fetch = (url, init) => {
  const { pathname, search } = new URL(String(url), input.base)
  return nativeFetch(input.base + pathname + search, init)
}
const { memoryAPI } = await import(pathToFileURL(input.checkout + '/src/api/memory.ts').href)
const { apiClient } = await import(pathToFileURL(input.checkout + '/src/api/client.ts').href)
const { createMemoryMessagesAPI } = await import(pathToFileURL(input.checkout + '/src/api/memory-messages.ts').href)
apiClient.setAuthToken(input.token)
const messages = createMemoryMessagesAPI(input.base)
const { team, personal, private: hidden, foreign } = input.ids
if (input.adopted) {
  await messages.updateState(team, 900, false)
} else {
  const memory_id = [team, personal, hidden, foreign]
  const visible = [team, personal].sort()
  const { memory_list } = await memoryAPI.memory.list()
  assert.deepEqual(memory_list.map(row => row.id).sort(), visible)
  assert.notEqual(memory_list[0].embd_id, memory_list[1].embd_id)
  assert.match(memory_list[0].embedding_space, /^[a-f0-9]{64}$/)
  assert.equal(memory_list[0].embedding_space, memory_list[1].embedding_space)
  const shared = await memoryAPI.memory.update(team, { permissions: 'team', description: 'web team edit' })
  assert.equal(shared.id, team)
  assert.equal(shared.permissions, 'team')
  await assert.rejects(memoryAPI.memory.update(team, { permissions: 'me', description: 'must not commit' }))
  const saved = await memoryAPI.memory.update(personal, { name: 'personal', description: 'web edit' })
  assert.equal(saved.name, 'personal')
  assert.equal(saved.id, personal)
  const listed = await messages.list({ memory_id })
  assert.deepEqual(listed.map(row => row.memory_id).sort(), visible)
  const found = await messages.search({ memory_id, query: 'personal', similarity_threshold: 0 })
  assert.deepEqual(found.map(row => row.memory_id).sort(), visible)
  assert.equal((await messages.getContent(team, 900)).content, 'team')
  await assert.rejects(messages.getContent(hidden, 900))
  await assert.rejects(messages.updateState(team, 900, false))
}
"""
    )
    for adopted in (False, True):
        if adopted:
            adopt_source_for_management(env, ids["team"])
        payload = {"checkout": str(checkout), "base": env["base"], "token": env["jwts"][1], "ids": ids, "adopted": adopted}
        result = subprocess.run(
            [str(tsx_runner(checkout)), "--tsconfig", str(checkout / "tsconfig.app.json"), str(script)],
            cwd=checkout,
            env={**os.environ, "MEMORY_TEST": json.dumps(payload)},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        with Session(env["engine"]) as reader:
            edited = reader.get(Memory, ids["personal"])
            assert edited.name == "personal" and edited.description == "web edit"
            shared = reader.get(Memory, ids["team"])
            assert shared.permissions == "team" and shared.description == "web team edit"
        stored = MessageService.get_by_message_id(ids["team"], 900, env["tenants"]["team"])
        if adopted:
            assert stored is None
        else:
            assert stored["status"]


def test_memory_type_follows_stored_rows_with_stale_size(memory_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db.joint_services import memory_message_service

    env = memory_api
    mid = env["memories"]["team"]
    owner = env["tenants"]["team"]
    route = f"/memories/{mid}"
    body = {"memory_type": ["raw", "semantic"]}
    monkeypatch.setattr(memory_message_service, "get_memory_size_cache", lambda *args: 0)
    assert MessageService.update_message({"memory_id": mid, "message_id": 900}, {"status": False}, owner, mid)
    assert request(env, "PUT", route, json=body)["retcode"] != 0
    with Session(env["engine"]) as db:
        assert db.get(Memory, mid).memory_type == 1
    assert MessageService.delete_message({"memory_id": mid}, owner, mid)
    monkeypatch.setattr(memory_message_service, "get_memory_size_cache", lambda *args: 100)
    result = request(env, "PUT", route, json=body)
    assert result["retcode"] == 0, result
    assert set(request(env, "GET", route + "/config")["data"]["memory_type"]) == set(body["memory_type"])
    with Session(env["engine"]) as db:
        assert db.get(Memory, mid).memory_type != 1
    assert MessageService.has_stored_messages(env["tenants"]["personal"], env["memories"]["personal"])
