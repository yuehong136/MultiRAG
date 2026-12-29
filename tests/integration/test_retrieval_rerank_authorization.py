"""Real SQL/auth/registered HTTP routes, with controlled provider and ranking IO."""

import hashlib
import json
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
import requests
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import APIToken, Document, Knowledgebase, Task, Tenant, TenantModel, User, UserTenant, get_db
from api.db.joint_services import tenant_model_service as models
from common import resources
from tests.support.resource_journal import ResourceJournal
from tests.support.retrieval_rerank_api import input_hash, record_http_input
from tests.support.retrieval_rerank_api import rerank_api as rerank_api
from tests.support.web_consumer import tsx_runner


def snapshot(engine: sa.Engine) -> str:
    with Session(engine) as db:
        state = {model.__tablename__: [row.to_dict() for row in db.scalars(sa.select(model))] for model in (Knowledgebase, TenantModel, Document, Task, APIToken)}
    return hashlib.sha256(json.dumps(state, sort_keys=True, default=str).encode()).hexdigest()


def post(env: dict[str, Any], route: str, datasets: list[str], model_id: str | int, *, authenticated: bool = True, extras: dict[str, Any] | None = None) -> requests.Response:
    body: dict[str, Any] = {"question": "q", "tenant_rerank_id": model_id}
    token = env["token"]
    if route == "embedded":
        path, body["kb_id"], token = "/searchbots/retrieval", datasets, env["beta"]
    else:
        path = {"sdk": "/retrieval", "collection": "/datasets/search", "single": f"/datasets/{datasets[0]}/search"}[route]
        body["dataset_ids"] = datasets
    url = env["base"] + "/api/v1" + path
    headers = {"Authorization": "Bearer " + token} if authenticated else {}
    payload = {**body, **(extras or {})}
    record_http_input(env["journal"], "POST", url, payload, headers)
    response = requests.post(url, headers=headers, json=payload, timeout=30)
    if route == "embedded" and not authenticated:
        assert response.status_code == 200
        assert response.json() == {"code": 102, "message": "Authorization is not valid!"}
        assert response.headers["Cache-Control"] == "no-store"
    else:
        assert response.status_code == (401 if not authenticated else 422 if isinstance(model_id, int) else 200), response.text
    return response


def business_code(result: dict[str, Any]) -> int:
    # Embedded SDK keeps its existing retcode envelope; REST uses code.
    return result["code"] if "code" in result else result["retcode"]


def test_registered_http_scope_and_zero_denial_side_effects(rerank_api: dict[str, Any]) -> None:
    env = rerank_api
    ids, models_by_owner = env["ids"], env["model_ids"]
    before = snapshot(env["engine"])
    checks: list[dict[str, Any]] = []
    for route in ("sdk", "embedded", "collection", "single"):
        for selection, model, reason in (
            ([ids["own"]], models_by_owner["foreign"], "foreign model"),
            ([ids["own"]], uuid4().hex, "missing model"),
            ([ids["own"]], 0, "zero model id"),
            ([ids["own"], ids["foreign"]], models_by_owner["caller"], "mixed unauthorized datasets"),
            ([ids["own"]], models_by_owner["caller"], "missing auth"),
        ):
            for name in ("decoded", "providers", "fetch", "translation", "metadata", "schedule"):
                env[name].reset_mock()
            response = post(env, route, selection, model, authenticated=reason != "missing auth", extras={"cross_languages": ["English"], "tenant_id": env["owners"]["foreign"]})
            result = response.json()
            code = response.status_code if response.status_code == 422 else business_code(result)
            assert code != 0, (route, reason, result)
            if reason in {"foreign model", "missing model"}:
                assert code == 109, (route, reason, result)
            for name in ("decoded", "providers", "fetch", "translation", "metadata", "schedule"):
                env[name].assert_not_called()
            assert snapshot(env["engine"]) == before and not env["writes"]
            checks.append({"route": route, "case": reason, "code": code, "provider_calls": 0, "credential_resolutions": 0, "writes": 0, "scheduled": 0})
        # SDK ownership remains strict. Shared access is exercised by the two
        # REST variants and embedded route without broadening SDK permissions.
        allowed_cases = [(["own"], "caller")] if route == "sdk" else [(["shared"], "caller"), (["shared"], "shared"), (["own", "shared"], "shared")]
        for datasets, model_owner in allowed_cases:
            result = post(env, route, [ids[dataset] for dataset in datasets], models_by_owner[model_owner]).json()
            assert business_code(result) == 0, (route, datasets, model_owner, result)
            reranker = env["fetch"].call_args.kwargs["rerank_mdl"]
            assert reranker.tenant_id == env["owners"][model_owner]
            assert reranker.model_config["id"] == models_by_owner[model_owner]
            assert not env["writes"] and snapshot(env["engine"]) == before
            checks.append({"route": route, "case": f"allowed {datasets} dataset / {model_owner} model", "code": 0})
    for route in ("embedded", "collection", "single"):
        env["decoded"].reset_mock()
        env["providers"].reset_mock()
        result = post(env, route, [ids["own"], ids["incompatible"]], models_by_owner["caller"]).json()
        assert business_code(result) != 0, result
        env["decoded"].assert_not_called()
        env["providers"].assert_not_called()
    assert snapshot(env["engine"]) == before
    (env["evidence"] / "http-cases.json").write_text(json.dumps(checks, indent=2))


def test_sdk_rerank_reference_precedence(rerank_api: dict[str, Any]) -> None:
    env = rerank_api
    url = f"{env['base']}/api/v1/retrieval"
    headers = {"Authorization": f"Bearer {env['token']}"}
    valid_id = env["model_ids"]["caller"]
    foreign_id = env["model_ids"]["foreign"]
    body = {"dataset_ids": [env["ids"]["own"]], "question": "q"}
    previous = snapshot(env["engine"])

    cases = [
        ({"tenant_rerank_id": valid_id, "rerank_id": foreign_id}, 200, 0, valid_id),
        ({"tenant_rerank_id": foreign_id, "rerank_id": valid_id}, 200, 109, None),
        ({"tenant_rerank_id": None, "rerank_id": valid_id}, 200, 0, valid_id),
        ({"rerank_id": "rerank@OpenAI"}, 200, 100, None),
        ({"rerank_id": 1}, 422, 422, None),
        ({"tenant_rerank_id": 1, "rerank_id": valid_id}, 422, 422, None),
        ({"tenant_rerank_id": None, "rerank_id": ""}, 200, 0, None),
    ]
    for fields, status, code, model_id in cases:
        env["fetch"].reset_mock()
        payload = {**body, **fields}
        record_http_input(env["journal"], "POST", url, payload, headers)
        response = requests.post(url, headers=headers, json=payload, timeout=30)
        assert response.status_code == status, response.text
        assert (response.status_code if status == 422 else business_code(response.json())) == code, response.text
        if code:
            env["fetch"].assert_not_called()
        else:
            reranker = env["fetch"].call_args.kwargs["rerank_mdl"]
            assert (reranker.model_config["id"] if reranker is not None else None) == model_id
    assert not env["writes"] and snapshot(env["engine"]) == previous


def test_sql_empty_scope_and_intersection_never_decode_foreign_credentials(rerank_api: dict[str, Any]) -> None:
    env = rerank_api
    with Session(env["engine"]) as db:
        for scope, tenant in ((set(), None), ({env["owners"]["caller"]}, None), ({env["owners"]["foreign"]}, env["owners"]["caller"])):
            env["decoded"].reset_mock()
            with pytest.raises(LookupError):
                models.get_model_config_by_id(db, env["model_ids"]["foreign"], allowed_tenant_ids=scope, tenant_id=tenant)
            env["decoded"].assert_not_called()
        config = models.get_model_config_by_id(db, env["model_ids"]["shared"], allowed_tenant_ids={env["owners"]["caller"], env["owners"]["shared"]})
        assert config["tenant_id"] == env["owners"]["shared"]


@pytest.mark.external_consumer
def test_real_web_retrieval_consumer_observes_authorization(rerank_api: dict[str, Any]) -> None:
    env = rerank_api
    root = Path(os.environ["WEB_DATASET_CHECKOUT"])
    script = env["evidence"] / "web-rerank-consumer.mts"
    script_source = """import assert from 'node:assert/strict';
import {apiClient, APIError} from 'WEB_ROOT/src/api/client.ts';
import {knowledgeRestConfig} from 'WEB_ROOT/src/api/knowledge-config.ts';
import {knowledgeRetrievalAPI} from 'WEB_ROOT/src/api/knowledge-retrieval.ts';
knowledgeRestConfig.baseURL = process.env.RERANK_BASE + '/api';
apiClient.setAuthToken(process.env.RERANK_TOKEN!);
const args = {question:'q', kb_ids:[process.env.RERANK_DATASET!]};
for (const id of JSON.parse(process.env.RERANK_ALLOWED!)) {
 const result = await knowledgeRetrievalAPI.test({...args, tenant_rerank_id:id});
 assert.equal(result.total,0);
}
await assert.rejects(knowledgeRetrievalAPI.test({...args,tenant_rerank_id:process.env.RERANK_FOREIGN}),APIError);
console.log('Real Web retrieval consumer: own/shared models accepted; foreign model rejected');
""".replace("WEB_ROOT", str(root))
    script_sha256 = hashlib.sha256(script_source.encode()).hexdigest()
    env["journal"].event("reserve-web-consumer-script", path=str(script), input_sha256=script_sha256)
    script.write_text(script_source)
    consumer_files = [
        root / name
        for name in ("src/api/client.ts", "src/api/knowledge-config.ts", "src/api/knowledge-retrieval.ts", "tsconfig.app.json", "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock")
    ]
    runner = tsx_runner(root)
    consumer_inputs = {
        "base": env["base"],
        "dataset": env["ids"]["shared"],
        "allowed_models": [env["model_ids"]["caller"], env["model_ids"]["shared"]],
        "foreign_model": env["model_ids"]["foreign"],
        "token_sha256": hashlib.sha256(env["token"].encode()).hexdigest(),
        "script_sha256": script_sha256,
        "input_files": {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in [runner, *consumer_files] if path.is_file()},
    }
    command = [str(runner), "--tsconfig", str(root / "tsconfig.app.json"), str(script)]
    env["journal"].event("reserve-web-consumer-before-subprocess", command=command, cwd=str(root), inputs=consumer_inputs, input_sha256=input_hash(consumer_inputs))
    execution = subprocess.run(
        command,
        cwd=root,
        text=True,
        capture_output=True,
        timeout=90,
        env={
            **os.environ,
            "RERANK_BASE": env["base"],
            "RERANK_TOKEN": env["token"],
            "RERANK_DATASET": env["ids"]["shared"],
            "RERANK_ALLOWED": json.dumps([env["model_ids"]["caller"], env["model_ids"]["shared"]]),
            "RERANK_FOREIGN": str(env["model_ids"]["foreign"]),
        },
    )
    env["journal"].event("web-consumer-exit", raw_exit=execution.returncode)
    (env["evidence"] / "web-consumer.log").write_text(execution.stdout + execution.stderr)
    assert execution.returncode == 0, execution.stdout + execution.stderr


def test_mixed_retrieval_auth_sql_and_retired_operations(bootstrapped_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Real token/user/membership SQL; controlled provider IO; independent readback."""
    from datetime import timedelta

    from fastapi.testclient import TestClient

    from api.apps import app, manager
    from api.apps.restful_apis import chunk as route
    from api.db.services import task_service

    engine = bootstrapped_engine
    journal = ResourceJournal("mixed-retrieval-auth")
    roles = ["owner", "foreign", "inactive", "tenant_disabled", "missing_member", "member_disabled", "invited"]
    ids = {role: uuid4().hex for role in roles}
    tokens = {role: "auth-" + uuid4().hex for role in roles}
    duplicate, beta = "duplicate-" + uuid4().hex, "beta-" + uuid4().hex
    datasets = {role: uuid4().hex for role in ["owner", "foreign", "inactive"]}
    memberships = {role: uuid4().hex for role in roles if role != "missing_member"}
    emails = {role: ids[role] + "@mixed-auth.test" for role in roles}
    jwt = manager.create_access_token(data={"sub": ids["owner"]})
    inactive_jwt = manager.create_access_token(data={"sub": ids["inactive"]})
    expired = manager.create_access_token(data={"sub": ids["owner"]}, expires=timedelta(seconds=-1))
    invalid_jwt = "invalid.jwt.signature"
    evidence = Path(os.environ.get("F_AUTH_EVIDENCE", str(tmp_path))) / "mixed-auth.json"
    sql_inputs = {
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "users": ids,
        "memberships": memberships,
        "datasets": datasets,
        "api_tokens": [{"tenant_id": ids[role], "token_sha256": hashlib.sha256(value.encode()).hexdigest()} for role, value in tokens.items()],
        "extra_token_sha256": [hashlib.sha256(value.encode()).hexdigest() for value in (duplicate, beta, invalid_jwt, expired, inactive_jwt)],
    }
    journal.event(
        "reserve-sql-rows",
        database=engine.url.database,
        host=engine.url.host,
        port=engine.url.port,
        role=engine.url.username,
        users=ids,
        memberships=memberships,
        datasets=datasets,
        api_token_tenants=list(ids.values()),
        evidence=str(evidence),
        resources=sql_inputs,
        input_sha256=input_hash(sql_inputs),
    )
    report: dict[str, Any] = {"database": engine.url.database, "checks": [], "cleanup": False}

    def save() -> None:
        evidence.write_text(json.dumps(report, indent=2))
        evidence.chmod(0o600)

    def readback() -> str:
        with Session(engine) as db:
            rows = {
                model.__tablename__: [dict(row) for row in db.execute(sa.select(model.__table__).order_by(*model.__table__.primary_key.columns)).mappings()]
                for model in [User, Tenant, UserTenant, APIToken, Knowledgebase, Document, Task]
            }
        return hashlib.sha256(json.dumps(rows, sort_keys=True, default=str).encode()).hexdigest()

    writes: list[str] = []

    def capture_write(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool) -> None:
        if statement.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER", "TRUNCATE"}:
            writes.append(statement.lstrip().split()[0].upper())

    def request_db() -> Iterator[Session]:
        with Session(engine) as db:
            yield db

    fetch = AsyncMock(return_value={"total": 0, "chunks": [], "doc_aggs": []})
    provider = Mock(return_value=SimpleNamespace())
    storage, queue = Mock(), Mock()
    monkeypatch.setitem(app.dependency_overrides, get_db, request_db)
    monkeypatch.setitem(resources._state, "retriever", SimpleNamespace(retrieval=fetch, retrieval_by_children=lambda chunks, *_: chunks))
    monkeypatch.setitem(resources._state, "storage", storage)
    monkeypatch.setattr(task_service, "queue_tasks", queue)
    monkeypatch.setattr(route, "LLMBundle", provider)
    monkeypatch.setattr(route, "get_model_config_by_type_and_name", lambda *_a, **_k: {})
    monkeypatch.setattr(route, "label_question", lambda *_a: {})
    client: TestClient | None = None
    try:
        with Session(engine) as db:
            for role, identifier in ids.items():
                db.add(User(id=identifier, email=emails[role], nickname="Mixed auth", password="unused", access_token="active", is_active=role != "inactive"))
                db.add(Tenant(id=identifier, name="Mixed auth", llm_id="", embd_id="", asr_id="", img2txt_id="", parser_ids="naive", status="0" if role == "tenant_disabled" else "1"))
                if role in memberships:
                    db.add(
                        UserTenant(
                            id=memberships[role],
                            user_id=identifier,
                            tenant_id=identifier,
                            role="invite" if role == "invited" else "owner",
                            invited_by=identifier,
                            status="0" if role == "member_disabled" else "1",
                        )
                    )
                db.add(APIToken(tenant_id=identifier, token=tokens[role], beta=beta if role == "owner" else None, name="mixed-auth"))
            for role, identifier in datasets.items():
                db.add(
                    Knowledgebase(
                        id=identifier,
                        tenant_id=ids["owner"] if role == "inactive" else ids[role],
                        created_by=ids["owner"] if role == "inactive" else ids[role],
                        name="Mixed auth " + role,
                        permission="me",
                        embd_id="embedding",
                        parser_config={},
                        status="0" if role == "inactive" else "1",
                    )
                )
            for owner, value in [(ids["owner"], duplicate), (ids["foreign"], duplicate), (ids["owner"], invalid_jwt), (ids["owner"], expired), (ids["owner"], inactive_jwt)]:
                db.add(APIToken(tenant_id=owner, token=value, name="mixed-auth"))
            db.commit()
        before = readback()
        sa.event.listen(engine, "before_cursor_execute", capture_write)
        client = TestClient(app)
        original_request = client.request

        def recorded_request(method: str, url: str, **kwargs: Any) -> Any:
            record_http_input(journal, method, str(url), kwargs.get("json"), kwargs.get("headers"))
            return original_request(method, url, **kwargs)

        monkeypatch.setattr(client, "request", recorded_request)
        denied: list[tuple[str, str | None]] = [
            ("missing", None),
            ("invalid", "Bearer unknown"),
            ("wrong-scheme", "Basic " + tokens["owner"]),
            ("extra-part", "Bearer " + tokens["owner"] + " extra"),
            ("duplicate", "Bearer " + duplicate),
            ("beta", "Bearer " + beta),
            ("invalid-jwt-no-fallback", "Bearer " + invalid_jwt),
            ("expired-jwt-no-fallback", "Bearer " + expired),
            ("inactive-jwt-no-fallback", "Bearer " + inactive_jwt),
            *[(role, "Bearer " + tokens[role]) for role in roles if role not in {"owner", "foreign"}],
        ]
        for label, authorization in denied:
            response = client.post("/api/v1/retrieval", json={"question": "q", "dataset_ids": [datasets["owner"]]}, headers={} if authorization is None else {"Authorization": authorization})
            assert response.status_code == 401 and response.json()["code"] == 401, (label, response.text)
            assert readback() == before and not writes
            provider.assert_not_called()
            fetch.assert_not_called()
            assert not storage.mock_calls
            queue.assert_not_called()
            report["checks"].append({"case": label, "status": response.status_code, "code": response.json()["code"], "sql_unchanged": True, "provider_calls": 0})
        response = client.post(
            "/api/v1/retrieval", json={"question": "q", "dataset_ids": [datasets["owner"]]}, headers=[("Authorization", "Bearer " + tokens["owner"]), ("Authorization", "Bearer " + tokens["foreign"])]
        )
        assert response.status_code == 401 and response.json()["code"] == 401
        assert readback() == before and not writes
        provider.assert_not_called()
        fetch.assert_not_called()
        report["checks"].append({"case": "duplicate-header", "status": 401, "code": 401, "sql_unchanged": True})
        response = client.post("/api/v1/retrieval", json={"question": "q", "dataset_ids": [datasets["foreign"]]}, headers={"Authorization": "Bearer " + tokens["owner"]})
        assert response.status_code == 200 and response.json()["code"] == 102
        provider.assert_not_called()
        fetch.assert_not_called()
        report["checks"].append({"case": "foreign-dataset", "status": 200, "code": 102, "sql_unchanged": readback() == before})
        response = client.post("/api/v1/retrieval", json={"question": "q", "dataset_ids": [datasets["inactive"]]}, headers={"Authorization": "Bearer " + tokens["owner"]})
        assert response.status_code == 200 and response.json()["code"] == 102
        provider.assert_not_called()
        fetch.assert_not_called()
        report["checks"].append({"case": "inactive-dataset", "status": 200, "code": 102, "sql_unchanged": readback() == before})
        for label, credential in [("API", tokens["owner"]), ("JWT", jwt)]:
            response = client.post("/api/v1/retrieval", json={"question": "q", "dataset_ids": [datasets["owner"]]}, headers={"Authorization": "Bearer " + credential})
            assert response.status_code == 200 and response.json()["code"] == 0, response.text
            assert fetch.call_args.kwargs["kb_ids"] == [datasets["owner"]]
            report["checks"].append({"case": label, "status": 200, "code": 0, "controlled_retrieval": True})
        # Run the active MCP consumer through its real payload and HTTP adapter.
        # Dataset inventory/metadata are controlled ancillary boundaries here.
        import importlib.util

        import anyio
        import httpx

        spec = importlib.util.spec_from_file_location("multirag_f12_mcp", Path(__file__).resolve().parents[2] / "mcp/server/server.py")
        assert spec is not None and spec.loader is not None
        mcp_server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mcp_server)

        async def mcp_retrieval() -> dict[str, Any]:
            async def record_mcp_request(request: httpx.Request) -> None:
                record_http_input(journal, request.method, str(request.url), json.loads(request.content) if request.content else None, dict(request.headers))

            connector = mcp_server.MultiRAGConnector("http://testserver")
            connector._client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), event_hooks={"request": [record_mcp_request]})
            monkeypatch.setattr(connector, "list_datasets_structured", AsyncMock(return_value=[{"id": datasets["owner"], "name": "Mixed auth owner", "embedding_model": "embedding"}]))
            monkeypatch.setattr(connector, "_get_document_metadata_cache", AsyncMock(return_value=({}, {})))
            try:
                return await connector.retrieval(tokens["owner"], [datasets["owner"]], question="MCP witness")
            finally:
                await connector.close()

        result = anyio.run(mcp_retrieval)
        assert result["chunks"] == [] and result["pagination"]["total_chunks"] == 0
        assert fetch.call_args.args[0] == "MCP witness" and fetch.call_args.kwargs["kb_ids"] == [datasets["owner"]]
        report["checks"].append({"case": "actual-MCP-consumer", "controlled_dataset_metadata": True, "real_HTTP_and_auth": True})
        for method in ["POST", "DELETE"]:
            response = client.request(method, "/api/v1/datasets/unused/chunks", json={"document_ids": ["unused"]})
            assert response.status_code == 404
        response = client.request("DELETE", "/api/v1/agents/unused/sessions", json={"ids": ["unused"]})
        assert response.status_code == 405
        assert not writes and readback() == before
        report.update(request_sql_unchanged=True, request_writes=writes, controlled_provider_calls=provider.call_count, controlled_retrieval_calls=fetch.call_count)
    finally:
        if client is not None:
            client.close()
        if sa.event.contains(engine, "before_cursor_execute", capture_write):
            sa.event.remove(engine, "before_cursor_execute", capture_write)
        with Session(engine) as db:
            for model, condition in [
                (APIToken, APIToken.tenant_id.in_(list(ids.values()))),
                (Knowledgebase, Knowledgebase.id.in_(list(datasets.values()))),
                (UserTenant, UserTenant.id.in_(list(memberships.values()))),
                (Tenant, Tenant.id.in_(list(ids.values()))),
                (User, User.id.in_(list(ids.values()))),
            ]:
                db.execute(sa.delete(model).where(condition))
            db.commit()
        with Session(engine) as db:
            remaining = {
                model.__tablename__: db.scalar(sa.select(sa.func.count()).select_from(model).where(condition))
                for model, condition in [
                    (APIToken, APIToken.tenant_id.in_(list(ids.values()))),
                    (Knowledgebase, Knowledgebase.id.in_(list(datasets.values()))),
                    (UserTenant, UserTenant.id.in_(list(memberships.values()))),
                    (Tenant, Tenant.id.in_(list(ids.values()))),
                    (User, User.id.in_(list(ids.values()))),
                ]
            }
            assert not any(remaining.values()), remaining
        report["cleanup_remaining"] = remaining
        journal.event("sql-cleanup-readback", database=engine.url.database, owned_rows_absent=True)
        report["cleanup"] = True
        save()


def test_shared_retrieval_page_and_size(rerank_api: dict[str, Any]) -> None:
    env = rerank_api
    before = snapshot(env["engine"])
    base = env["base"] + "/api/v1/searchbots/retrieval"
    headers = {"Authorization": "Bearer " + env["beta"]}
    data = {"question": "q", "kb_id": [env["ids"]["own"]], "tenant_rerank_id": env["model_ids"]["caller"]}
    for fields in ({"page": False}, {"page": "1"}, {"page": 1.5}, {"page": 0}, {"page_size": 10}, {"size": 101}, {"size": -1}, {"size": 0}, {"size": True}, {"page": 2**62, "size": 2}):
        response = requests.post(base, headers=headers, json={**data, **fields}, timeout=30)
        assert response.status_code == 422, (fields, response.text)
    for name in ("decoded", "providers", "fetch", "translation", "metadata", "schedule"):
        env[name].assert_not_called()
    for fields, expected in [({}, (1, 30)), ({"page": None, "size": None}, (1, 30)), ({"page": 2, "size": 100}, (2, 100))]:
        env["fetch"].reset_mock()
        response = requests.post(base, headers=headers, json={**data, **fields}, timeout=30)
        assert response.status_code == 200 and response.json()["retcode"] == 0, response.text
        env["fetch"].assert_awaited_once()
        assert env["fetch"].await_args.args[5:7] == expected
    assert not env["writes"] and snapshot(env["engine"]) == before
