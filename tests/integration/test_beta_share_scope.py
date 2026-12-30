"""Real beta-token SQL and registered HTTP object scope, with controlled IO."""

import asyncio
import hashlib
import json
import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from api.db.db_models import APIToken, Dialog, Document, Knowledgebase, Search, Task, Tenant, User, UserCanvas, UserTenant, get_async_db, get_db
from common import resources
from tests.support.resource_journal import ResourceJournal


def test_beta_share_credentials_and_resource_scope(bootstrapped_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from api.apps import app, manager
    from api.apps.restful_apis import bot as route
    from api.db.services import dialog_service, task_service

    engine = bootstrapped_engine
    monkeypatch.setattr(engine, "hide_parameters", True)
    journal = ResourceJournal("beta-share-scope")
    roles = ["owner", "foreign", "inactive", "disabled_member"]
    owners = {role: uuid4().hex for role in roles}
    memberships = {role: uuid4().hex for role in [*roles, "invited", "disabled"]}
    datasets = {role: uuid4().hex for role in ["owner", "foreign"]}
    searches = {role: uuid4().hex for role in ["owner", "foreign", "disabled_member"]}
    agents = {role: uuid4().hex for role in ["owner", "foreign"]}
    tokens = {role: uuid4().hex for role in roles}
    beta = {role: uuid4().hex for role in [*roles, "duplicate"]}
    names = "bs-" + uuid4().hex[:12]
    evidence = Path(os.environ.get("F_BETA_EVIDENCE", str(tmp_path))) / "beta-share-scope.json"
    journal.event(
        "reserve-sql-rows",
        database=engine.url.database,
        host=engine.url.host,
        port=engine.url.port,
        users=owners,
        memberships=memberships,
        datasets=datasets,
        searches=searches,
        agents=agents,
        api_token_name=names,
        evidence=str(evidence),
        borrowed="PostgreSQL service only; no Redis/storage/provider/listener created",
    )
    report: dict[str, Any] = {"database": engine.url.database, "checks": [], "cleanup": False, "controlled_io": True}
    tables = [User, Tenant, UserTenant, APIToken, Knowledgebase, Search, UserCanvas, Document, Task]

    def readback() -> str:
        with Session(engine) as db:
            rows = {model.__tablename__: [dict(row) for row in db.execute(sa.select(model.__table__).order_by(*model.__table__.primary_key.columns)).mappings()] for model in tables}
        return hashlib.sha256(json.dumps(rows, sort_keys=True, default=str).encode()).hexdigest()

    def save() -> None:
        evidence.write_text(json.dumps(report, indent=2))
        evidence.chmod(0o600)

    async_engine = create_async_engine(engine.url, poolclass=NullPool)
    async_sessions = async_sessionmaker(async_engine, expire_on_commit=False)

    def sync_db() -> Iterator[Session]:
        with Session(engine) as db:
            yield db

    async def async_db() -> AsyncIterator[AsyncSession]:
        async with async_sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, sync_db)
    monkeypatch.setitem(app.dependency_overrides, get_async_db, async_db)
    for dependency in [route.beta_token_required, route.async_beta_token_required]:
        assert dependency not in app.dependency_overrides
    writes: list[str] = []

    def capture_write(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool) -> None:
        verb = statement.lstrip().split()[0].upper()
        if verb in {"INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER", "TRUNCATE"}:
            writes.append(verb)

    business_reads: list[str] = []
    original_search, original_agent = route.SearchService.get_detail, route.UserCanvasService.get_by_id
    original_accessible = route.KnowledgebaseService.accessible

    def search_detail(db: Session, search_id: str) -> dict[str, Any]:
        business_reads.append("search")
        return original_search(db, search_id)

    def agent_detail(db: Session, agent_id: str) -> Any:
        business_reads.append("agent")
        return original_agent(db, agent_id)

    def dataset_visible(db: Session, kb_id: str, user_id: str) -> bool:
        business_reads.append("dataset")
        return original_accessible(db, kb_id, user_id)

    monkeypatch.setattr(route.SearchService, "get_detail", search_detail)
    monkeypatch.setattr(route.UserCanvasService, "get_by_id", agent_detail)
    monkeypatch.setattr(route.KnowledgebaseService, "accessible", dataset_visible)
    mindmap = AsyncMock(return_value={"id": "controlled-root"})
    ask = Mock(wraps=route.async_ask)
    forbidden = Mock(side_effect=AssertionError("Denied shared request reached provider, retrieval or queue"))
    monkeypatch.setattr(route, "gen_mindmap", mindmap)
    monkeypatch.setattr(route, "async_ask", ask)
    for name in ["LLMBundle", "get_model_config_by_type_and_name", "get_tenant_default_model_by_type", "build_named_bundle_async", "build_bundle_by_id_async"]:
        monkeypatch.setattr(route, name, forbidden)
    for name in ["_resolve_model_config", "detached_bundle"]:
        monkeypatch.setattr(dialog_service, name, forbidden)
    monkeypatch.setattr(task_service, "queue_tasks", forbidden)
    storage = Mock()
    monkeypatch.setitem(resources._state, "storage", storage)
    monkeypatch.setitem(resources._state, "retriever", forbidden)
    monkeypatch.setitem(resources._state, "kg_retriever", forbidden)
    client: TestClient | None = None
    conditions = [
        (APIToken, APIToken.name == names),
        (Knowledgebase, Knowledgebase.id.in_(list(datasets.values()))),
        (Search, Search.id.in_(list(searches.values()))),
        (UserCanvas, UserCanvas.id.in_(list(agents.values()))),
        (UserTenant, UserTenant.id.in_(list(memberships.values()))),
        (Tenant, Tenant.id.in_(list(owners.values()))),
        (User, User.id.in_(list(owners.values()))),
    ]
    try:
        with Session(engine) as db:
            for role, identifier in owners.items():
                db.add(User(id=identifier, email=identifier + "@beta-scope.test", nickname="Beta scope", password="unused", access_token="active"))
                db.add(Tenant(id=identifier, name="Beta scope", llm_id="", embd_id="", asr_id="", img2txt_id="", parser_ids="naive", status="0" if role == "inactive" else "1"))
                db.add(UserTenant(id=memberships[role], user_id=identifier, tenant_id=identifier, role="owner", invited_by=identifier))
                db.add(APIToken(tenant_id=identifier, token=tokens[role], beta=beta[role], name=names))
            db.add(UserTenant(id=memberships["invited"], user_id=owners["owner"], tenant_id=owners["foreign"], role="invite", invited_by=owners["foreign"]))
            db.add(UserTenant(id=memberships["disabled"], user_id=owners["owner"], tenant_id=owners["disabled_member"], role="normal", invited_by=owners["disabled_member"], status="0"))
            for role, identifier in datasets.items():
                db.add(Knowledgebase(id=identifier, tenant_id=owners[role], created_by=owners[role], name="Beta " + role, permission="me", embd_id="embedding", parser_config={}))
            for role, identifier in searches.items():
                db.add(
                    Search(
                        id=identifier,
                        tenant_id=owners[role],
                        created_by=owners[role],
                        name="Beta " + role,
                        search_config={"chat_id": "controlled", "kb_ids": [datasets.get(role, datasets["foreign"])]},
                    )
                )
            for role, identifier in agents.items():
                db.add(UserCanvas(id=identifier, user_id=owners[role], title="Beta " + role, dsl={}))
            for role in ["owner", "foreign"]:
                db.add(APIToken(tenant_id=owners[role], token=uuid4().hex, beta=beta["duplicate"], name=names))
            db.commit()
        before = readback()
        for target in [engine, async_engine.sync_engine]:
            sa.event.listen(target, "before_cursor_execute", capture_write)
        client = TestClient(app)
        invalid: list[tuple[str, Any]] = [
            ("missing", {}),
            ("invalid", {"Authorization": "Bearer unknown"}),
            ("wrong-scheme", {"Authorization": "Basic " + beta["owner"]}),
            ("extra-part", {"Authorization": "Bearer " + beta["owner"] + " extra"}),
            ("duplicate-beta-rows", {"Authorization": "Bearer " + beta["duplicate"]}),
            ("inactive-tenant", {"Authorization": "Bearer " + beta["inactive"]}),
            ("API-token", {"Authorization": "Bearer " + tokens["owner"]}),
            ("JWT", {"Authorization": "Bearer " + manager.create_access_token(data={"sub": owners["owner"]})}),
            ("duplicate-headers", [("Authorization", "Bearer " + beta["owner"]), ("Authorization", "Bearer " + beta["foreign"])]),
        ]
        for label, headers in invalid:
            for method, path, body in [
                ("GET", f"/api/v1/agentbots/{agents['owner']}/inputs", None),
                ("POST", "/api/v1/searchbots/mindmap", {"question": "q", "kb_ids": [datasets["owner"]]}),
            ]:
                response = client.request(method, path, json=body, headers=headers)
                assert response.status_code == 200 and response.json() == {"code": 102, "message": "Authorization is not valid!"}, (label, response.text)
                assert response.headers["cache-control"] == "no-store"
                assert readback() == before and not writes and not business_reads
                mindmap.assert_not_awaited()
                ask.assert_not_called()
                forbidden.assert_not_called()
                assert not storage.mock_calls
                report["checks"].append({"case": label, "method": method, "status": 401, "code": 109, "sql_unchanged": True, "handler_io": 0})
        headers = {"Authorization": "Bearer " + beta["owner"]}
        for role in ["foreign", "disabled_member"]:
            for method, path, body in [
                ("GET", f"/api/v1/searchbots/detail?search_id={searches[role]}", None),
                ("POST", "/api/v1/searchbots/related_questions", {"question": "q", "search_id": searches[role]}),
                ("POST", "/api/v1/searchbots/ask", {"question": "q", "kb_ids": [datasets["owner"]], "search_id": searches[role]}),
                ("POST", "/api/v1/searchbots/mindmap", {"question": "q", "kb_ids": [datasets["owner"]], "search_id": searches[role]}),
            ]:
                response = client.request(method, path, json=body, headers=headers)
                assert response.status_code == 200 and response.json()["code"] == 109, response.text
                assert "text/event-stream" not in response.headers["content-type"]
                report["checks"].append({"case": role + "-search", "method": method, "code": 109, "provider_calls": 0})
        for path, selected in [
            ("mindmap", []),
            ("ask", [datasets["foreign"]]),
            ("mindmap", [datasets["foreign"]]),
            ("ask", [datasets["owner"], datasets["foreign"]]),
            ("mindmap", [datasets["owner"], datasets["foreign"]]),
        ]:
            response = client.post("/api/v1/searchbots/" + path, json={"question": "q", "kb_ids": selected}, headers=headers)
            assert response.status_code == 200 and response.json()["code"] == 109, response.text
            assert "text/event-stream" not in response.headers["content-type"]
            report["checks"].append({"case": path + "-denied-datasets", "count": len(selected), "code": 109, "provider_calls": 0})
        forbidden.assert_not_called()
        mindmap.assert_not_awaited()
        ask.assert_not_called()
        assert readback() == before and not writes and not storage.mock_calls
        response = client.post("/api/v1/searchbots/ask", json={"question": "q", "kb_ids": []}, headers=headers)
        assert response.status_code == 200 and "text/event-stream" in response.headers["content-type"]
        assert response.text.endswith("\n\n")
        frames = response.text.removesuffix("\n\n").split("\n\n")
        assert len(frames) == 2 and all(frame.startswith("data:") for frame in frames), response.text
        events = [json.loads(frame.removeprefix("data:")) for frame in frames]
        assert events == [
            {"code": 0, "message": "", "data": {"answer": "**ERROR**: No KB selected", "reference": {}, "final": True}},
            {"code": 0, "message": "", "data": True},
        ]
        ask.assert_called_once()
        assert ask.call_args.args[1:4] == ("q", [], owners["owner"])
        assert readback() == before and not writes and not forbidden.mock_calls and not storage.mock_calls
        mindmap.assert_not_awaited()
        report["checks"].append({"case": "ask-empty-selection", "events": events, "data_frames": len(frames), "sql_unchanged": True, "provider_calls": 0, "retrieval_calls": 0, "queue_calls": 0})
        response = client.get(f"/api/v1/searchbots/detail?search_id={searches['owner']}", headers=headers)
        assert response.status_code == 200 and response.json()["retcode"] == 0 and response.json()["data"]["id"] == searches["owner"]
        response = client.post("/api/v1/searchbots/mindmap", json={"question": "q", "kb_ids": [datasets["owner"]], "search_id": searches["owner"]}, headers=headers)
        assert response.status_code == 200 and response.json()["data"] == {"id": "controlled-root"}
        mindmap.assert_awaited_once()
        assert mindmap.call_args.args[2:4] == ([datasets["owner"]], owners["owner"])
        assert readback() == before and not writes and not storage.mock_calls
        forbidden.assert_not_called()
        assert not forbidden.mock_calls
        report.update(request_sql_unchanged=True, sql_hash=before, controlled_mindmap_calls=mindmap.await_count)
    finally:
        if client is not None:
            client.close()
        for target in [engine, async_engine.sync_engine]:
            if sa.event.contains(target, "before_cursor_execute", capture_write):
                sa.event.remove(target, "before_cursor_execute", capture_write)
        asyncio.run(async_engine.dispose())
        with Session(engine) as db:
            for model, condition in conditions:
                db.execute(sa.delete(model).where(condition))
            db.commit()
        with Session(engine) as db:
            remaining = {model.__tablename__: db.scalar(sa.select(sa.func.count()).select_from(model).where(condition)) for model, condition in conditions}
            assert not any(remaining.values()), remaining
        journal.event("sql-cleanup-readback", database=engine.url.database, owned_rows_absent=True, remaining=remaining)
        report.update(cleanup=True, remaining=remaining)
        save()


def check_search_detail_links(owner_client: httpx.Client, visitor: httpx.Client, engine: sa.Engine) -> None:
    """Run the same object-binding cases against either detail implementation."""
    from api.apps import manager
    from api.db.services.file_service import FileService

    journal = ResourceJournal("search-detail-links")
    owner, peer, first, second, other, member = [uuid4().hex for _ in range(6)]
    journal.event("reserve-sql", database=engine.url.database, owners=[owner, peer], searches=[first, second, other], membership=member, dialog_document_canvas=first, dataset=second)
    key, beta, duplicate, ambiguous = [uuid4().hex for _ in range(4)]
    with Session(engine) as db:
        for account in (owner, peer):
            db.add(User(id=account, email=account + "@detail.test", nickname="private-nick", access_token="active", avatar="private-avatar"))
            db.add(Tenant(id=account, name="Search test", llm_id="", embd_id="", asr_id="", img2txt_id="", parser_ids="naive"))
            db.add(UserTenant(id=account, user_id=account, tenant_id=account, role="owner", invited_by=account))
            db.add(APIToken(tenant_id=account, name="ambiguous", token=uuid4().hex, beta=duplicate))
        # Reuse the same path ID across services. A missing object must never
        # mask accidental recognition of a detail credential as a general beta.
        db.add(Dialog(id=first, name="Legacy dialog", tenant_id=owner, llm_id="local"))
        db.add(UserCanvas(id=first, title="Legacy agent", user_id=owner, dsl={}))
        db.add(Knowledgebase(id=second, tenant_id=owner, created_by=owner, name="Legacy dataset", permission="me", embd_id="embedding", parser_config={}))
        db.add(Document(id=first, kb_id=second, name="file.txt", location="file.txt", parser_id="naive", type="doc", created_by=owner))
        db.add(APIToken(tenant_id=owner, name="general", token=key, beta=beta))
        db.add(APIToken(tenant_id=owner, name="invalid", token=ambiguous, beta=ambiguous))
        db.add(UserTenant(id=member, user_id=owner, tenant_id=peer, role="normal", invited_by=peer))
        for obj, account in ((first, owner), (second, owner), (other, peer)):
            db.add(
                Search(
                    id=obj,
                    name="Public",
                    tenant_id=account,
                    created_by=account,
                    avatar="public-avatar",
                    search_config={"summary": True, "web_search": False, "kb_ids": ["private"], "chat_id": "private", "related_search": {"secret": True}},
                )
            )
        db.commit()

    def auth(value: str) -> dict[str, str]:
        return {"Authorization": "Bearer " + value}

    def sql_state() -> str:
        with Session(engine) as db:
            rows = [
                [dict(row) for row in db.execute(sa.select(table.__table__).order_by(*table.__table__.primary_key.columns)).mappings()]
                for table in (APIToken, Search, User, Tenant, UserTenant, Dialog, Document, Knowledgebase, UserCanvas)
            ]
        return hashlib.sha256(json.dumps(rows, sort_keys=True, default=str).encode()).hexdigest()

    def detail(credential: str, object_id: str, *, allow: bool = False) -> None:
        response = visitor.get("/api/v1/searchbots/detail", params={"search_id": object_id}, headers=auth(credential))
        body = response.json()
        code = body.get("code", body.get("retcode"))
        if not allow:
            assert response.status_code in (200, 401) and code in (109, 401, 102, 103) and not body.get("data")
            return
        assert response.status_code == 200 and code == 0 and response.headers["Cache-Control"] == "no-store"
        data = body["data"]
        assert data["id"] == object_id and data["avatar"] == "public-avatar"
        assert data["search_config"] == {"summary": True, "web_search": False}
        assert not {"nickname", "tenant_avatar", "token", "beta"}.intersection(data)

    owner_jwt = manager.create_access_token(data={"sub": owner})
    peer_jwt = manager.create_access_token(data={"sub": peer})
    path = "/api/v1/searches/" + first + "/share"

    def issue() -> str:
        response = owner_client.post(path, headers=auth(owner_jwt))
        assert response.status_code == 200 and response.json()["code"] == 0 and response.headers["Cache-Control"] == "no-store"
        value = str(response.json()["data"]["beta"])
        with Session(engine) as db:
            binding = db.scalars(sa.select(APIToken).where(APIToken.source == "search_detail", APIToken.dialog_id == first)).one()
            assert binding.tenant_id == owner and binding.beta is None and binding.token != value
            assert binding.description == hashlib.sha256(value.encode()).hexdigest()
        return value

    before = sql_state()
    for invalid in (key, owner_jwt, duplicate, ambiguous, "missing"):
        detail(invalid, first)
    for invalid in (peer_jwt, key):
        for method in ("POST", "DELETE"):
            assert owner_client.request(method, path, headers=auth(invalid)).json()["code"] == 109
    detail(beta, other, allow=True)
    assert sql_state() == before
    old = issue()
    detail(old, first, allow=True)
    link = issue()
    before = sql_state()
    detail(old, first)
    detail(link, first, allow=True)
    for wrong in (second, other, "missing"):
        detail(link, wrong)
    storage = Mock()
    storage.get.return_value = b"controlled"
    upload = AsyncMock(return_value={"id": "controlled", "created_by": owner})
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(resources._state, "storage", storage)
        patch.setattr(FileService, "upload_info", upload)
        for method, url, payload in [
            ("GET", "/api/v1/documents/" + first, None),
            ("GET", "/v1/conversation/getsse/" + first, None),
            ("POST", "/api/v1/agents/" + first + "/upload", None),
            ("POST", "/api/v1/searchbots/ask", {"question": "q", "search_id": first, "kb_ids": []}),
            ("POST", "/api/v1/searchbots/mindmap", {"question": "q", "search_id": first, "kb_ids": []}),
            ("GET", "/api/v1/chats", None),
        ]:
            response = owner_client.request(method, url, json=payload, headers=auth(link))
            result = response.json()
            assert response.status_code == 401 or (response.status_code == 200 and result.get("code", result.get("retcode")) == 102 and "valid" in str(result).lower()), (
                method,
                url,
                response.status_code,
            )
        assert not storage.mock_calls
        upload.assert_not_awaited()
        for credential, expected in [(link, 401), (beta, 200)]:
            response = owner_client.post("/api/v1/agents/" + first + "/upload", files={"file": ("file.txt", b"controlled", "text/plain")}, headers=auth(credential))
            assert response.status_code == expected
            if expected == 200:
                assert response.json()["retcode"] == 0
            else:
                upload.assert_not_awaited()
        upload.assert_awaited_once()
        assert upload.await_args.args[1] == owner
        response = owner_client.get("/v1/conversation/getsse/" + first, headers=auth(beta))
        assert response.json()["retcode"] == 0 and response.json()["data"]["id"] == first
        response = owner_client.get("/api/v1/documents/" + first, headers=auth(beta))
        assert response.content == b"controlled"
        storage.get.assert_called_once_with(second, "file.txt")
        journal.event("legacy-beta", existing_resources=True, dialog=True, authorized_document_reads=1, authorized_uploads=1, dedicated_io=0)
    listing = owner_client.get("/api/v1/system/tokens", headers=auth(owner_jwt)).json()["data"]
    assert all(row.get("source") != "search_detail" for row in listing)
    assert sql_state() == before
    journal.event(
        "bound-link",
        database=engine.url.database,
        sql_unchanged=before,
        checked=["JWT", "API", "duplicate", "ambiguous", "rotation", "cross-object", "cross-tenant", "document", "getsse", "agent-upload", "ask", "mindmap", "chat", "list"],
    )
    for model, row, credential, app_id in [(UserTenant, member, beta, other), (UserTenant, owner, link, first), (Search, first, link, first), (Tenant, owner, link, first), (User, owner, link, first)]:
        with engine.begin() as writer:
            writer.execute(sa.update(model).where(model.id == row).values(status="0"))
        before = sql_state()
        detail(credential, app_id)
        assert sql_state() == before
        with engine.begin() as writer:
            writer.execute(sa.update(model).where(model.id == row).values(status="1"))
        detail(credential, app_id, allow=True)
    for model, row, field, changed, restored in [
        (UserTenant, owner, "role", "normal", "owner"),
        (UserTenant, owner, "role", "admin", "owner"),
        (Search, first, "created_by", peer, owner),
        (Search, first, "tenant_id", peer, owner),
    ]:
        with engine.begin() as writer:
            writer.execute(sa.update(model).where(model.id == row).values({field: changed}))
        before = sql_state()
        detail(link, first)
        detail(beta, first, allow=True)
        # Losing the personal owner role already invalidates the Web principal.
        # Reassignment keeps it valid but the resource policy must deny access.
        denied = owner_client.delete(path, headers=auth(owner_jwt))
        assert (denied.status_code, denied.json()["code"]) == ((401, 401) if field == "role" else (200, 109))
        assert sql_state() == before
        with engine.begin() as writer:
            writer.execute(sa.update(model).where(model.id == row).values({field: restored}))
        detail(link, first, allow=True)
        journal.event("owner-change", field=field, ordinary_beta_allowed=True, dedicated_denied=True, sql_unchanged=before)
    for _ in range(2):
        assert owner_client.delete(path, headers=auth(owner_jwt)).json()["data"] is True
        detail(link, first)
    with Session(engine) as reader:
        assert reader.scalar(sa.select(sa.func.count()).select_from(APIToken).where(APIToken.dialog_id == first)) == 0
    journal.event("revocation", remaining=0, disabled_checks=["joined-member", "owner-membership", "search", "tenant", "user"])


def test_bound_search_detail_links(bootstrapped_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.apps import app
    from api.db import db_models

    engine = bootstrapped_engine
    async_engine = create_async_engine(engine.url, poolclass=NullPool, hide_parameters=True)

    def sync_db() -> Iterator[Session]:
        with Session(engine) as db:
            yield db

    async def async_db() -> AsyncIterator[AsyncSession]:
        async with AsyncSession(async_engine, expire_on_commit=False) as db:
            yield db

    monkeypatch.setattr(db_models, "SessionLocal", lambda: Session(engine))
    monkeypatch.setitem(app.dependency_overrides, get_db, sync_db)
    monkeypatch.setitem(app.dependency_overrides, get_async_db, async_db)
    client = TestClient(app)
    try:
        check_search_detail_links(client, client, engine)
    finally:
        client.close()
        asyncio.run(async_engine.dispose())
