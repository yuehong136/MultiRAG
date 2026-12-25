"""Owned PostgreSQL evidence for the model gateway.

The data plane and the management routes run against a scratch database; the
upstream model service is a controlled transport. The caller side is the real
OpenAI Python SDK, driven through the in-process gateway application.
"""

import asyncio
import json
import sys
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import anthropic
import httpx
import openai
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from api.db.db_models import GatewayDailyUsage, GatewayImportedCredential, GatewayKey, GatewayModelHealth, GatewayModelSetting, GatewayRequestLog, GatewaySetting
from api.db.services import model_provider_service
from api.db.services.model_deletion_policy import collect_blocking_model_references
from api.model_gateway import pricing, web_search
from api.model_gateway.app import create_app
from api.model_gateway.health import HealthChecker, HealthResult
from api.model_gateway.keys import hash_key
from api.model_gateway.pricing import PriceTable, default_table
from api.model_gateway.router import Router
from api.model_gateway.store import RequestLogEntry, SqlGatewayStore
from api.model_gateway.web_search import Hit, SearchSettings, SearchTool
from common.app_config import ModelGatewayConfig, get_app_config
from tests.support.database import _alembic_config
from tests.support.live_transcription import PIECE, Service, listening_in_a_thread
from tests.support.model_gateway import MANAGEMENT_PREFIX as _PREFIX
from tests.support.model_gateway import QUIET, anthropic_sdk, data_plane, instance_id, logs, management, register_model, sdk
from tests.support.provider_instances import owned_engine as owned_engine
from tests.support.provider_instances import tenant
from tests.support.resource_journal import ResourceJournal
from tests.support.served import served
from tests.support.spoken import SpeechService

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _no_background_work(monkeypatch: pytest.MonkeyPatch) -> None:
    """The management app reads the process configuration: keep it from fetching prices or showing health."""
    settings = get_app_config().model_gateway
    monkeypatch.setattr(settings, "health_check_interval_seconds", 0.0)
    monkeypatch.setattr(settings, "price_map_refresh_hours", 0.0)


_GATEWAY_MODELS = (GatewayModelSetting, GatewaySetting, GatewayKey, GatewayImportedCredential, GatewayRequestLog, GatewayDailyUsage, GatewayModelHealth)


_DELTA = (
    b'data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"qwen-upstream","choices":[{"index":0,"delta":{"role":"assistant","content":"hi"},"finish_reason":null}],"usage":null}\n\n'
)
_STOP = b'data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"qwen-upstream","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":null}\n\n'
_USAGE_ONLY = b'data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"qwen-upstream","choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}\n\n'
_DONE = b"data: [DONE]\n\n"
# float32 little-endian [1.0, 2.0], the encoding the OpenAI SDK asks for by default.
_EMBEDDING_B64 = "AACAPwAAAEA="


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


class _Upstream:
    """A controlled OpenAI-compatible model service."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        # The headers of each request, in the same order.
        self.headers: list[httpx.Headers] = []
        # Hosts that answer 503 for now.
        self.failing: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append({"url": str(request.url), "authorization": request.headers.get("authorization"), "body": body})
        self.headers.append(request.headers)
        if request.url.host in self.failing:
            return httpx.Response(503, json={"error": {"message": "overloaded", "code": "overloaded"}})
        if request.url.path.endswith("/responses"):
            answer = _response_object(body["model"])
            if body.get("stream"):
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Chunks(_response_events(answer)))
            return httpx.Response(200, json=answer)
        if request.url.path.endswith("/v1/messages"):
            # An Anthropic-protocol service: cached input is reported apart from input_tokens.
            usage = {"input_tokens": 4, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 30, "output_tokens": 2}
            if body.get("stream"):
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Chunks(_messages_events(usage)))
            return httpx.Response(
                200,
                json={
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": body["model"],
                    "content": [{"type": "text", "text": "hi"}],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": usage,
                },
            )
        if request.url.path.endswith("/text-rerank"):
            # DashScope's native rerank service has its own envelope.
            return httpx.Response(200, json={"output": {"results": [{"index": 1, "relevance_score": 0.8}, {"index": 0, "relevance_score": 0.2}]}, "usage": {"total_tokens": 9}, "request_id": "ds-1"})
        if request.url.path.endswith("/rerank"):
            return httpx.Response(200, json={"id": "r1", "results": [{"index": 1, "relevance_score": 0.8}, {"index": 0, "relevance_score": 0.2}], "meta": {"tokens": {"input_tokens": 7}}})
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(
                200, json={"object": "list", "model": body["model"], "data": [{"object": "embedding", "index": 0, "embedding": _EMBEDDING_B64}], "usage": {"prompt_tokens": 4, "total_tokens": 4}}
            )
        if body.get("stream"):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Chunks([_DELTA, _STOP, _USAGE_ONLY, _DONE]))
        return httpx.Response(
            200,
            json={
                "id": "c1",
                "object": "chat.completion",
                "created": 1,
                "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            },
        )


def _response_object(model: str) -> dict[str, Any]:
    """A completed OpenAI Responses object, with the fields the SDK's types require."""
    text = {"type": "output_text", "text": "hi", "annotations": []}
    return {
        "id": "resp_1",
        "object": "response",
        "created_at": 1,
        "status": "completed",
        "model": model,
        "output": [{"type": "message", "id": "msg_1", "role": "assistant", "status": "completed", "content": [text]}],
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "usage": {"input_tokens": 9, "input_tokens_details": {"cached_tokens": 4}, "output_tokens": 2, "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 11},
    }


def _response_events(answer: dict[str, Any]) -> list[bytes]:
    def event(kind: str, number: int, **fields: Any) -> bytes:
        return f"event: {kind}\ndata: {json.dumps({'type': kind, 'sequence_number': number, **fields})}\n\n".encode()

    return [
        event("response.created", 0, response={**answer, "status": "in_progress", "output": [], "usage": None}),
        event("response.output_text.delta", 1, item_id="msg_1", output_index=0, content_index=0, delta="hi", logprobs=[]),
        event("response.completed", 2, response=answer),
    ]


def _messages_events(usage: dict[str, int]) -> list[bytes]:
    def event(kind: str, **fields: Any) -> bytes:
        return f"event: {kind}\ndata: {json.dumps({'type': kind, **fields})}\n\n".encode()

    message = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-native", "content": [], "stop_reason": None, "stop_sequence": None, "usage": {**usage, "output_tokens": 1}}
    return [
        event("message_start", message=message),
        event("content_block_start", index=0, content_block={"type": "text", "text": ""}),
        event("content_block_delta", index=0, delta={"type": "text_delta", "text": "hi"}),
        event("content_block_stop", index=0),
        event("message_delta", delta={"stop_reason": "end_turn", "stop_sequence": None}, usage={"output_tokens": usage["output_tokens"]}),
        event("message_stop"),
    ]


def _revisions() -> tuple[Any, Any]:
    scripts = ScriptDirectory.from_config(_alembic_config())
    tables, catalog = scripts.get_revision("d1f3a5c7e9b2"), scripts.get_revision("f3b5d7e9a1c2")
    assert tables is not None and tables.down_revision == "c9e1f3a5b7d9"
    assert catalog is not None and catalog.down_revision == "d1f3a5c7e9b2"
    return tables.module, catalog.module


def _point_at(monkeypatch: pytest.MonkeyPatch, connection: sa.Connection, schema: str, *migrations: Any) -> None:
    for migration in migrations:
        monkeypatch.setattr(migration, "SCHEMA", schema)
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))


def _assert_schema_matches_models(connection: sa.Connection, schema: str) -> None:
    inspector = sa.inspect(connection)
    for model in _GATEWAY_MODELS:
        table = model.__table__
        actual = {column["name"]: column for column in inspector.get_columns(table.name, schema=schema)}
        assert set(actual) == set(table.columns.keys()), table.name
        for column in table.columns:
            assert actual[column.name]["type"].compile(dialect=connection.dialect) == column.type.compile(dialect=connection.dialect), column.name
            assert actual[column.name]["nullable"] == column.nullable, column.name
        expected_indexes = {(tuple(column.name for column in index.columns), bool(index.unique)) for index in table.indexes}
        actual_indexes = {(tuple(index["column_names"]), bool(index["unique"])) for index in inspector.get_indexes(table.name, schema=schema) if not index.get("duplicates_constraint")}
        assert actual_indexes == expected_indexes, table.name
        expected_unique = {tuple(column.name for column in item.columns) for item in table.constraints if isinstance(item, sa.UniqueConstraint)}
        assert {tuple(item["column_names"]) for item in inspector.get_unique_constraints(table.name, schema=schema)} == expected_unique, table.name
        assert {item["name"] for item in inspector.get_check_constraints(table.name, schema=schema)} == {item.name for item in table.constraints if isinstance(item, sa.CheckConstraint)}
    assert not inspector.has_table("t_ai_gateway_models", schema=schema)


def test_catalog_rejects_model_first_alias_index_with_wrong_predicate(owned_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    _, catalog = _revisions()
    with owned_engine.begin() as connection:
        _point_at(monkeypatch, connection, "usr_ai", catalog)
        connection.exec_driver_sql("DROP INDEX usr_ai.ix_gateway_model_settings_tenant_alias")
        connection.exec_driver_sql("CREATE INDEX ix_gateway_model_settings_tenant_alias ON usr_ai.t_ai_gateway_model_settings (tenant_id, alias) WHERE alias IS NULL")
        with pytest.raises(RuntimeError, match="Missing model gateway index: t_ai_gateway_model_settings"):
            catalog.upgrade()


def test_gateway_schema_matches_models_on_both_bootstrap_paths(owned_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fresh metadata and sequential gateway upgrades agree on constraints and types."""
    tables_revision, catalog_revision = _revisions()
    identity_revision = ScriptDirectory.from_config(_alembic_config()).get_revision("f7a9c2e4b6d8").module
    cost = ScriptDirectory.from_config(_alembic_config()).get_revision("0a2c4e6f8b1d")
    assert cost is not None and cost.down_revision == "f7a9c2e4b6d8"
    cost_revision = cost.module
    deployments = ScriptDirectory.from_config(_alembic_config()).get_revision("1b3d5f7a9c2e")
    assert deployments is not None and deployments.down_revision == "0a2c4e6f8b1d"
    deployments_revision = deployments.module
    health = ScriptDirectory.from_config(_alembic_config()).get_revision("2c4e6a8b0d1f")
    assert health is not None and health.down_revision == "1b3d5f7a9c2e"
    health_revision = health.module
    classes = ScriptDirectory.from_config(_alembic_config()).get_revision("3d5f7b9c1e2a")
    assert classes is not None and classes.down_revision == "2c4e6a8b0d1f"
    classes_revision = classes.module
    imports = ScriptDirectory.from_config(_alembic_config()).get_revision("4e60a8ca2f17")
    assert imports is not None and imports.down_revision == classes.revision
    import_revision = imports.module
    clients = ScriptDirectory.from_config(_alembic_config()).get_revision("5f71b9db3028")
    assert clients is not None and clients.down_revision == imports.revision
    client_revision = clients.module
    routes = ScriptDirectory.from_config(_alembic_config()).get_revision("6a82c0ec4139")
    assert routes is not None and routes.down_revision == clients.revision
    route_revision = routes.module
    quotas = ScriptDirectory.from_config(_alembic_config()).get_revision("7c4e1f9a2b6d")
    assert quotas is not None and quotas.down_revision == routes.revision
    quota_revision = quotas.module
    search = ScriptDirectory.from_config(_alembic_config()).get_revision("8d5f2a0b3c7e")
    assert search is not None and search.down_revision == quotas.revision
    search_revision = search.module
    units = ScriptDirectory.from_config(_alembic_config()).get_revision("9f6a3c1d7e2b")
    assert units is not None and units.down_revision == search.revision
    unit_revision = units.module
    images = ScriptDirectory.from_config(_alembic_config()).get_revision("a63f1c2d9e80")
    assert images is not None and images.down_revision == "c8e79f41b650"
    image_revision = images.module
    budget = ScriptDirectory.from_config(_alembic_config()).get_revision("fa7298cbe416")
    assert budget is not None and budget.down_revision == "e51217aa64bf"
    budget_revision = budget.module
    journal = ResourceJournal("model_gateway_schema")
    for model_first in (False, True):
        schema = "model_gateway_" + uuid.uuid4().hex[:12]
        journal.event("reserve-schema", schema=schema, database=owned_engine.url.database, model_first=model_first)
        with owned_engine.begin() as connection:
            connection.execute(sa.schema.CreateSchema(schema))
            _point_at(
                monkeypatch,
                connection,
                schema,
                tables_revision,
                catalog_revision,
                identity_revision,
                cost_revision,
                deployments_revision,
                health_revision,
                classes_revision,
                import_revision,
                client_revision,
                route_revision,
                quota_revision,
                search_revision,
                unit_revision,
                image_revision,
                budget_revision,
            )
            if model_first:
                metadata = sa.MetaData()
                for model in _GATEWAY_MODELS:
                    model.__table__.to_metadata(metadata, schema=schema)
                metadata.create_all(connection)
            else:
                tables_revision.upgrade()
                catalog_revision.upgrade()
                catalog_revision.upgrade()
                identity_revision._migrate_gateway_references(connection, identity_revision._gateway_reference_tables(connection))
                # Calls made before costs existed are folded into the daily sums.
                logs_table = sa.Table("t_ai_gateway_request_logs", sa.MetaData(), autoload_with=connection, schema=schema)
                old = datetime(2026, 11, 20, 23, 30, tzinfo=UTC)
                call = {"tenant_id": "t", "key_id": "key-0", "key_name": "runner", "endpoint": "chat.completions", "started_at": old, "duration_ms": 10}
                for row in (
                    {
                        **call,
                        "id": "r1",
                        "upstream_model_id": "a" * 32,
                        "upstream_model_name": "qwen",
                        "status_code": 200,
                        "prompt_tokens": 3,
                        "completion_tokens": 2,
                        "total_tokens": 5,
                        "usage_source": "reported",
                    },
                    {**call, "id": "r2", "upstream_model_id": "a" * 32, "upstream_model_name": "qwen", "status_code": 502, "error_type": "upstream_error", "usage_source": "unavailable"},
                    {**call, "id": "r3", "status_code": 404, "error_type": "invalid_request_error", "usage_source": "unavailable", "started_at": old + timedelta(hours=1)},
                ):
                    connection.execute(logs_table.insert().values(**row))
            # Running it again, or over tables created from the models, changes nothing.
            cost_revision.upgrade()
            cost_revision.upgrade()
            if not model_first:
                # A preferred model used to take every call to its shared name; order 1 keeps it first.
                before = sa.Table("t_ai_gateway_model_settings", sa.MetaData(), autoload_with=connection, schema=schema)
                connection.execute(before.insert().values(id="p-1", tenant_id="t", model_id="e" * 32, preferred=True, created_by="u"))
                connection.execute(before.insert().values(id="p-2", tenant_id="t", model_id="f" * 32, created_by="u"))
            deployments_revision.upgrade()
            deployments_revision.upgrade()
            health_revision.upgrade()
            health_revision.upgrade()
            classes_revision.upgrade()
            classes_revision.upgrade()
            import_revision.upgrade()
            import_revision.upgrade()
            client_revision.upgrade()
            client_revision.upgrade()
            route_revision.upgrade()
            route_revision.upgrade()
            if not model_first:
                # A key used to have one quota, for a day or a month, in two columns of its own.
                before_quotas = sa.Table("t_ai_gateway_keys", sa.MetaData(), autoload_with=connection, schema=schema)
                connection.execute(before_quotas.insert().values(id="q-month", tenant_id="t", name="monthly", secret_hash="1" * 64, created_by="u", token_quota=5000, quota_period="month"))
                connection.execute(before_quotas.insert().values(id="q-none", tenant_id="t", name="free", secret_hash="2" * 64, created_by="u"))
            quota_revision.upgrade()
            quota_revision.upgrade()
            search_revision.upgrade()
            search_revision.upgrade()
            unit_revision.upgrade()
            unit_revision.upgrade()
            image_revision.upgrade()
            image_revision.upgrade()
            budget_revision.upgrade()
            budget_revision.upgrade()
            _assert_schema_matches_models(connection, schema)
            if not model_first:
                after_quotas = sa.Table("t_ai_gateway_keys", sa.MetaData(), autoload_with=connection, schema=schema)

                def held() -> dict[str, Any]:
                    return {row.id: row.quotas for row in connection.execute(sa.select(after_quotas.c.id, after_quotas.c.quotas)).all()}

                # The quota a key had is one of tokens.
                assert held() == {"q-month": [{"window": "month", "unit": "tokens", "limit": 5000}], "q-none": []}
                # Going back, a quota loses its unit and a budget is lost; then what the older shape has room for is kept:
                # one quota, for a day or a month.
                both = [{"window": "5h", "unit": "tokens", "limit": 100}, {"window": "day", "unit": "tokens", "limit": 700}, {"window": "day", "unit": "usd", "limit": 2.5}]
                connection.execute(after_quotas.update().where(after_quotas.c.id == "q-none").values(quotas=both))
                unit_revision.downgrade()
                assert held() == {"q-month": [{"window": "month", "tokens": 5000}], "q-none": [{"window": "5h", "tokens": 100}, {"window": "day", "tokens": 700}]}
                search_revision.downgrade()
                quota_revision.downgrade()
                older = sa.Table("t_ai_gateway_keys", sa.MetaData(), autoload_with=connection, schema=schema)
                assert {row.id: (row.token_quota, row.quota_period) for row in connection.execute(sa.select(older)).all()} == {"q-month": (5000, "month"), "q-none": (700, "day")}
                assert "ck_gateway_keys_quota" in {item["name"] for item in sa.inspect(connection).get_check_constraints("t_ai_gateway_keys", schema=schema)}
                quota_revision.upgrade()
                search_revision.upgrade()
                unit_revision.upgrade()
                assert held() == {"q-month": [{"window": "month", "unit": "tokens", "limit": 5000}], "q-none": [{"window": "day", "unit": "tokens", "limit": 700}]}
                _assert_schema_matches_models(connection, schema)
                connection.execute(sa.Table("t_ai_gateway_keys", sa.MetaData(), autoload_with=connection, schema=schema).delete())
            health_table = sa.Table("t_ai_gateway_model_health", sa.MetaData(), autoload_with=connection, schema=schema)
            limited = {"id": "h-1", "tenant_id": "t", "model_id": "a" * 32, "status": "rate_limited", "failure_class": "rate_limit", "response_time_ms": 3, "checked_at": datetime.now(UTC)}
            connection.execute(health_table.insert().values(**limited))
            assert connection.scalar(sa.select(health_table.c.source)) == "probe"
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(health_table.insert().values(**{**limited, "id": "h-2", "model_id": "b" * 32, "status": "broken"}))
            if not model_first:
                after = sa.Table("t_ai_gateway_model_settings", sa.MetaData(), autoload_with=connection, schema=schema)
                assert dict(connection.execute(sa.select(after.c.id, after.c.deployment_order)).all()) == {"p-1": 1, "p-2": None}
                connection.execute(after.delete())
            if not model_first:
                daily = sa.Table("t_ai_gateway_daily_usage", sa.MetaData(), autoload_with=connection, schema=schema)
                folded = {
                    (str(row.date), row.model_id): (
                        row.api_requests,
                        row.successful_requests,
                        row.failed_requests,
                        row.usage_unknown_requests,
                        row.total_tokens,
                        row.total_response_time_ms,
                        row.model_name,
                    )
                    for row in connection.execute(sa.select(daily)).all()
                }
                assert folded == {("2026-11-20", "a" * 32): (2, 1, 1, 1, 5, 20, "qwen"), ("2026-11-21", ""): (1, 0, 1, 1, 0, 10, None)}
                connection.execute(daily.delete())
                connection.execute(logs_table.delete())

            settings_table = sa.Table("t_ai_gateway_model_settings", sa.MetaData(), autoload_with=connection, schema=schema)
            tenant_table = sa.Table("t_ai_gateway_settings", sa.MetaData(), autoload_with=connection, schema=schema)
            keys = sa.Table("t_ai_gateway_keys", sa.MetaData(), autoload_with=connection, schema=schema)
            connection.execute(keys.insert().values(id="key-1", tenant_id="t", name="runner", secret_hash="a" * 64, created_by="u"))
            assert connection.scalar(sa.select(keys.c.allowed_instance_ids)) == []
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(keys.update().values(ipm_limit=0))
            with connection.begin_nested() as restore:
                connection.execute(keys.update().values(ipm_limit=4))
                with pytest.raises(RuntimeError, match="remove image limits"):
                    image_revision.downgrade()
                connection.execute(keys.update().values(ipm_limit=None, quotas=[{"window": "day", "unit": "image_usd", "limit": 1}]))
                with pytest.raises(RuntimeError, match="remove image limits"):
                    image_revision.downgrade()
                connection.execute(keys.update().values(quotas=[]))
                image_revision.downgrade()
                # Direct image calls can be restored from daily rows even after log cleanup.
                # Only the explicit image portion of a hosted call belongs in the image budget.
                stamp = datetime(2026, 12, 1, 23, 59, tzinfo=UTC)
                bucket = {"tenant_id": "t", "key_id": "key-1", "key_name": "runner"}
                prior = sa.Table("t_ai_gateway_daily_usage", sa.MetaData(), autoload_with=connection, schema=schema)
                for endpoint in ("images.generations", "images.edits", "responses"):
                    connection.execute(prior.insert().values(**bucket, id=endpoint, date=stamp.date(), endpoint=endpoint, spend=10))
                history = sa.Table("t_ai_gateway_request_logs", sa.MetaData(), autoload_with=connection, schema=schema)
                connection.execute(
                    history.insert().values(**bucket, id="hosted", endpoint="responses", status_code=200, started_at=stamp, duration_ms=1, usage_details={"image_generation": {"cost_usd": "0.025"}})
                )
                image_revision.upgrade()
                image_revision.upgrade()
                _assert_schema_matches_models(connection, schema)
                restored = sa.Table("t_ai_gateway_daily_usage", sa.MetaData(), autoload_with=connection, schema=schema)
                assert dict(connection.execute(sa.select(restored.c.endpoint, restored.c.image_spend)).all()) == {
                    "images.generations": 10,
                    "images.edits": 10,
                    "responses": Decimal("0.025"),
                }
                restore.rollback()
            connection.execute(settings_table.insert().values(id="s-1", tenant_id="t", model_id="a" * 32, created_by="u"))
            connection.execute(settings_table.insert().values(id="s-2", tenant_id="t", model_id="b" * 32, created_by="u"))
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(settings_table.insert().values(id="s-3", tenant_id="t", model_id="a" * 32, created_by="u"))
            # Models given the same alias are the deployments of that name.
            connection.execute(settings_table.update().where(settings_table.c.id == "s-1").values(alias="chat-default", create_time=1))
            connection.execute(settings_table.update().where(settings_table.c.id == "s-2").values(alias="chat-default", create_time=2))
            connection.execute(settings_table.insert().values(id="s-4", tenant_id="other", model_id="a" * 32, alias="chat-default", created_by="u"))
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(settings_table.update().where(settings_table.c.id == "s-2").values(rpm_limit=0))
            assert connection.scalar(sa.select(settings_table.c.enabled).where(settings_table.c.id == "s-2")) is True
            connection.execute(tenant_table.insert().values(id="g-1", tenant_id="t"))
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(tenant_table.insert().values(id="g-2", tenant_id="t"))
            assert connection.scalar(sa.select(tenant_table.c.new_models_enabled)) is True

            with pytest.raises(RuntimeError, match="persisted model gateway data"):
                catalog_revision.downgrade()
            # The older schema cannot say "rate limited": such results go, and the status rule is the old one again.
            with connection.begin_nested() as probe:
                connection.execute(keys.update().where(keys.c.id == "key-1").values(import_digest="b" * 64))
                with pytest.raises(RuntimeError, match="pre-import backup"):
                    import_revision.downgrade()
                probe.rollback()
            import_revision.downgrade()
            classes_revision.downgrade()
            assert connection.scalar(sa.select(sa.func.count()).select_from(health_table)) == 0
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(
                    sa.text(f"INSERT INTO {schema}.t_ai_gateway_model_health (id, tenant_id, model_id, status, response_time_ms, checked_at) VALUES ('h-3', 't', 'c', 'rate_limited', 1, now())")
                )
            health_revision.downgrade()
            assert not sa.inspect(connection).has_table("t_ai_gateway_model_health", schema=schema)
            assert "previous_secret_hash" not in {column["name"] for column in sa.inspect(connection).get_columns("t_ai_gateway_keys", schema=schema)}
            # Going back, an alias is unique again: the earliest model keeps it.
            deployments_revision.downgrade()
            assert dict(connection.execute(sa.select(settings_table.c.id, settings_table.c.alias)).all()) == {"s-1": "chat-default", "s-2": None, "s-4": "chat-default"}
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(settings_table.update().where(settings_table.c.id == "s-2").values(alias="chat-default"))
            assert "attempts" not in {column["name"] for column in sa.inspect(connection).get_columns("t_ai_gateway_request_logs", schema=schema)}
            for table in (settings_table, tenant_table, keys):
                connection.execute(table.delete())
            budget_revision.downgrade()
            cost_revision.downgrade()
            assert not sa.inspect(connection).has_table("t_ai_gateway_daily_usage", schema=schema)
            catalog_revision.downgrade()
            assert sa.inspect(connection).has_table("t_ai_gateway_models", schema=schema)
            assert "allowed_instance_ids" not in {column["name"] for column in sa.inspect(connection).get_columns("t_ai_gateway_keys", schema=schema)}
            tables_revision.downgrade()
            assert sa.inspect(connection).get_table_names(schema=schema) == []
            connection.execute(sa.schema.DropSchema(schema))
        journal.event("schema-cleanup-readback", schema=schema, absent=True)


def test_published_models_and_key_scopes_are_carried_into_the_catalog(owned_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    tables_revision, catalog_revision = _revisions()
    journal = ResourceJournal("model_gateway_carry_over")
    schema = "model_gateway_" + uuid.uuid4().hex[:12]
    journal.event("reserve-schema", schema=schema, database=owned_engine.url.database)
    with owned_engine.begin() as connection:
        connection.execute(sa.schema.CreateSchema(schema))
        # The registrations the carry-over reads, reduced to the columns it uses.
        metadata = sa.MetaData(schema=schema)
        llms = sa.Table("t_ai_tenant_llms", metadata, sa.Column("id", sa.BigInteger(), primary_key=True), sa.Column("tenant_id", sa.String(32)))
        models = sa.Table("t_ai_tenant_models", metadata, sa.Column("id", sa.BigInteger(), primary_key=True), sa.Column("model_name", sa.String(128)))
        metadata.create_all(connection)
        connection.execute(llms.insert(), [{"id": 1, "tenant_id": "gw"}, {"id": 2, "tenant_id": "gw"}, {"id": 3, "tenant_id": "gw"}, {"id": 10, "tenant_id": "untouched"}])
        connection.execute(models.insert(), [{"id": 1, "model_name": "qwen-plus"}, {"id": 2, "model_name": "bge-m3"}, {"id": 3, "model_name": "never-published"}, {"id": 10, "model_name": "x"}])
        _point_at(monkeypatch, connection, schema, tables_revision, catalog_revision)
        tables_revision.upgrade()
        published, keys, _logs = tables_revision._tables()
        connection.execute(
            published.insert(),
            [
                {
                    "id": "p-chat",
                    "tenant_id": "gw",
                    "name": "chat-default",
                    "model_id": 1,
                    "model_type": "chat",
                    "status": "active",
                    "rpm_limit": 600,
                    "description": "main",
                    "created_by": "op",
                    "create_time": 1,
                },
                {
                    "id": "p-old",
                    "tenant_id": "gw",
                    "name": "chat-legacy",
                    "model_id": 1,
                    "model_type": "chat",
                    "status": "inactive",
                    "rpm_limit": None,
                    "description": None,
                    "created_by": "op",
                    "create_time": 0,
                },
                {
                    "id": "p-embed",
                    "tenant_id": "gw",
                    "name": "bge-m3",
                    "model_id": 2,
                    "model_type": "embedding",
                    "status": "inactive",
                    "rpm_limit": None,
                    "description": None,
                    "created_by": "op",
                    "create_time": 2,
                },
            ],
        )
        connection.execute(
            keys.insert(),
            [
                {
                    "id": "k-narrow",
                    "tenant_id": "gw",
                    "name": "narrow",
                    "secret_hash": "a" * 64,
                    "created_by": "op",
                    "allow_all_models": False,
                    "allowed_model_ids": ["p-chat", "p-embed", "p-old", "gone"],
                },
                {"id": "k-all", "tenant_id": "gw", "name": "all", "secret_hash": "b" * 64, "created_by": "op", "allow_all_models": True, "allowed_model_ids": []},
            ],
        )

        catalog_revision.upgrade()

        settings_table, _tenant_table = catalog_revision._tables()
        carried = {row.model_id: row for row in connection.execute(sa.select(settings_table)).all()}
        assert set(carried) == {1, 2, 3}
        # The active publication wins; its name becomes the alias, its limits stay.
        assert (carried[1].tenant_id, carried[1].enabled, carried[1].alias, carried[1].rpm_limit, carried[1].description, carried[1].created_by) == ("gw", True, "chat-default", 600, "main", "op")
        # A publication named like the model needs no alias; an inactive one is a closed model.
        assert (carried[2].enabled, carried[2].alias) == (False, None)
        # Nothing could call an unpublished model before, so it starts closed.
        assert (carried[3].enabled, carried[3].alias) == (False, None)
        scopes = {
            row.id: (row.allow_all_models, row.allowed_model_ids, row.allowed_instance_ids)
            for row in connection.execute(sa.select(sa.Table("t_ai_gateway_keys", sa.MetaData(), autoload_with=connection, schema=schema))).all()
        }
        assert scopes == {"k-narrow": (False, [1, 2], []), "k-all": (True, [], [])}
        assert not sa.inspect(connection).has_table("t_ai_gateway_models", schema=schema)
        connection.execute(sa.schema.DropSchema(schema, cascade=True))
    journal.event("schema-cleanup-readback", schema=schema, absent=True)


def _run(coroutine: Any) -> Any:
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None) as runner:
        return runner.run(coroutine)


def test_gateway_serves_registered_models_with_scoped_keys(owned_engine: Engine) -> None:
    owner, other_owner = uuid.uuid4().hex, uuid.uuid4().hex
    with Session(owned_engine) as db:
        db.add_all([tenant(owner), tenant(other_owner)])
        chat_id = register_model(db, owner, "VLLM", "qwen-upstream___VLLM", "chat", "http://models.internal:8000", "upstream-secret")
        closed_id = register_model(db, owner, "VLLM", "qwen-closed", "chat", "http://models.internal:8000", "upstream-secret")
        embed_id = register_model(db, owner, "Xinference", "bge-upstream", "embedding", "http://models.internal:9997/v1", "x")
        hosted_id = register_model(db, owner, "Gemini", "gemini-hosted", "chat", "https://generativelanguage.googleapis.com", "hosted-secret")
        twin_id = register_model(db, owner, "OpenAI-API-Compatible", "qwen-upstream", "chat", "http://twin.internal:8000", "twin-secret")
        foreign_id = register_model(db, other_owner, "VLLM", "foreign-model", "chat", "http://models.internal:8001", "foreign-secret")
        vllm = instance_id(db, owner, "VLLM")
        db.commit()
    upstream = _Upstream()
    hello = [{"role": "user", "content": "hello"}]

    with management(owned_engine, owner) as admin:
        # Every registered model is in the catalog; nothing has to be published.
        catalog = admin.get(f"{_PREFIX}/catalog").json()["data"]
        models = {item["model_id"]: item for item in catalog["models"]}
        assert set(models) == {chat_id, closed_id, embed_id, hosted_id, twin_id}
        assert catalog["new_models_enabled"] is True
        assert {item["provider"] for item in catalog["connections"]} == {"VLLM", "Xinference", "Gemini", "OpenAI-API-Compatible"}
        chat = models[chat_id]
        assert (chat["call_name"], chat["state"], chat["enabled_by_default"], chat["shares_name"], chat["servable_types"]) == ("qwen-upstream", "callable", True, True, ["chat"])
        assert chat["names"] == ["qwen-upstream", "VLLM/qwen-upstream", "VLLM/default/qwen-upstream"]
        assert models[twin_id]["call_name"] == "OpenAI-API-Compatible/qwen-upstream"
        # Two models share the bare name, so a call to it may be served by either.
        assert chat["pools"] == models[twin_id]["pools"] == [{"name": "qwen-upstream", "deployments": 2}]
        assert (chat["weight"], chat["order"], models[embed_id]["pools"]) == (1, None, [])
        # Order 1 makes this one the first choice and leaves the twin as its stand-in.
        ordered = admin.patch(f"{_PREFIX}/catalog/models/{chat_id}", json={"order": 1, "weight": 3}).json()["data"]
        assert (ordered["order"], ordered["weight"]) == (1, 3)
        assert admin.patch(f"{_PREFIX}/catalog/models/{chat_id}", json={"order": 0}).status_code in (400, 422)
        # Gemini's image adapter does not make its chat protocol an OpenAI-compatible deployment.
        assert (models[hosted_id]["state"], models[hosted_id]["reason"]) == ("unavailable", "endpoint_not_supported")

        closed = admin.patch(f"{_PREFIX}/catalog/models/{closed_id}", json={"enabled": False}).json()["data"]
        assert (closed["state"], closed["enabled_by_default"]) == ("closed", False)
        aliased = admin.patch(f"{_PREFIX}/catalog/models/{embed_id}", json={"alias": "embed-default", "description": "bge"}).json()["data"]
        assert (aliased["call_name"], aliased["names"][1], aliased["description"], aliased["enabled"]) == ("embed-default", "bge-upstream", "bge", True)
        # A name another model answers to cannot become an alias; other owners' models do not exist here.
        assert admin.patch(f"{_PREFIX}/catalog/models/{twin_id}", json={"alias": "qwen-upstream"}).status_code == 409
        assert admin.patch(f"{_PREFIX}/catalog/models/{foreign_id}", json={"enabled": False}).status_code == 404
        assert admin.patch(f"{_PREFIX}/catalog/models/{twin_id}", json={"preferred": True}).json()["data"]["call_name"] == "qwen-upstream"
        assert admin.patch(f"{_PREFIX}/catalog/models/{twin_id}", json={"preferred": False}).json()["data"]["call_name"] == "OpenAI-API-Compatible/qwen-upstream"

        full_key = admin.post(f"{_PREFIX}/keys", json={"name": "eval-runner", "allow_all_models": True}).json()["data"]
        connection_key = admin.post(f"{_PREFIX}/keys", json={"name": "vllm-only", "allowed_instance_ids": [vllm]}).json()["data"]
        narrow_key = admin.post(f"{_PREFIX}/keys", json={"name": "indexing-job", "tags": {"purpose": "index"}, "allowed_model_ids": [embed_id]}).json()["data"]
        empty_key = admin.post(f"{_PREFIX}/keys", json={"name": "no-models"}).json()["data"]
        assert admin.post(f"{_PREFIX}/keys", json={"name": "bad-model", "allowed_model_ids": [foreign_id]}).status_code == 400
        assert admin.post(f"{_PREFIX}/keys", json={"name": "bad-connection", "allowed_instance_ids": ["missing"]}).status_code == 400
        assert admin.post(f"{_PREFIX}/keys", json={"name": "eval-runner"}).status_code == 409
        listed = {item["name"]: item for item in admin.get(f"{_PREFIX}/keys").json()["data"]}
        assert set(listed) == {"eval-runner", "vllm-only", "indexing-job", "no-models"}
        assert (listed["vllm-only"]["allowed_instance_ids"], listed["indexing-job"]["allowed_model_ids"]) == ([vllm], [embed_id])
        assert all("key" not in item and full_key["key"] not in json.dumps(item) for item in listed.values())
    with Session(owned_engine) as reader:
        stored = reader.get(GatewayKey, full_key["id"])
        assert stored is not None and stored.secret_hash == hash_key(full_key["key"])
        assert full_key["key"] not in json.dumps(stored.to_dict(), default=str)
        assert stored.description is None and stored.tags is None and stored.last_used_at is None

    with data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
        client = sdk(gateway, full_key["key"])
        assert {model.id for model in client.models.list().data} == {"qwen-upstream", "embed-default", "OpenAI-API-Compatible/qwen-upstream"}
        assert [model.id for model in sdk(gateway, connection_key["key"]).models.list().data] == ["qwen-upstream"]
        assert [model.id for model in sdk(gateway, narrow_key["key"]).models.list().data] == ["embed-default"]
        assert sdk(gateway, empty_key["key"]).models.list().data == []

        completion = client.chat.completions.create(model="qwen-upstream", messages=hello, user="job-7")
        assert completion.choices[0].message.content == "hi"
        assert completion.usage is not None and completion.usage.total_tokens == 5
        assert upstream.requests[-1] == {
            "url": "http://models.internal:8000/v1/chat/completions",
            "authorization": "Bearer upstream-secret",
            "body": {"model": "qwen-upstream", "messages": hello, "user": "job-7"},
        }
        # A provider-qualified name reaches the model it names.
        client.chat.completions.create(model="OpenAI-API-Compatible/qwen-upstream", messages=hello)
        assert (upstream.requests[-1]["url"], upstream.requests[-1]["authorization"], upstream.requests[-1]["body"]["model"]) == (
            "http://twin.internal:8000/v1/chat/completions",
            "Bearer twin-secret",
            "qwen-upstream",
        )

        chunks = list(client.chat.completions.create(model="VLLM/default/qwen-upstream", messages=hello, stream=True))
        assert "".join(chunk.choices[0].delta.content or "" for chunk in chunks) == "hi"
        # The gateway asked upstream for usage; the caller did not, and sees no usage chunk.
        assert upstream.requests[-1]["body"]["stream_options"] == {"include_usage": True}
        assert all(chunk.choices for chunk in chunks)

        # The SDK requests base64 embeddings by default and decodes them itself.
        embedding = client.embeddings.create(model="embed-default", input="text to embed")
        assert embedding.data[0].embedding == [1.0, 2.0]
        assert upstream.requests[-1]["url"] == "http://models.internal:9997/v1/embeddings"
        assert upstream.requests[-1]["authorization"] is None
        assert upstream.requests[-1]["body"] == {"model": "bge-upstream", "input": "text to embed", "encoding_format": "base64"}

        forwarded = len(upstream.requests)
        with pytest.raises(openai.PermissionDeniedError) as denied:
            sdk(gateway, narrow_key["key"]).chat.completions.create(model="qwen-upstream", messages=[])
        assert denied.value.code == "model_not_allowed"
        with pytest.raises(openai.PermissionDeniedError):
            sdk(gateway, connection_key["key"]).embeddings.create(model="embed-default", input="x")
        for name in ("qwen-closed", "gpt-4o"):
            with pytest.raises(openai.NotFoundError) as missing:
                client.chat.completions.create(model=name, messages=[])
            assert missing.value.code == "model_not_found"
        # A model that is registered but cannot be served is a model the caller cannot have: final, like an unknown name.
        with pytest.raises(openai.NotFoundError) as unsupported:
            client.chat.completions.create(model="gemini-hosted", messages=[])
        assert (unsupported.value.status_code, unsupported.value.code) == (404, "model_unavailable")
        assert unsupported.value.response.headers["x-should-retry"] == "false"
        with pytest.raises(openai.BadRequestError) as mismatch:
            client.embeddings.create(model="qwen-upstream", input="x")
        assert mismatch.value.code == "model_endpoint_mismatch"
        with pytest.raises(openai.AuthenticationError) as forged:
            sdk(gateway, full_key["key"][:-1] + ("A" if full_key["key"][-1] != "A" else "B")).models.list()
        assert forged.value.code == "invalid_api_key"
        assert len(upstream.requests) == forwarded

        # The first choice is down: the same call is answered by the other deployment of the name.
        upstream.failing.add("models.internal")
        rescued = client.chat.completions.create(model="qwen-upstream", messages=hello)
        assert rescued.choices[0].message.content == "hi"
        assert [item["url"] for item in upstream.requests[forwarded:]] == ["http://models.internal:8000/v1/chat/completions", "http://twin.internal:8000/v1/chat/completions"]
        # A key scoped to the failing connection has nowhere else to go.
        with pytest.raises(openai.InternalServerError) as stranded:
            sdk(gateway, connection_key["key"]).chat.completions.create(model="qwen-upstream", messages=hello)
        assert (stranded.value.status_code, stranded.value.code) == (502, "upstream_error")
        assert len(upstream.requests) == forwarded + 3
        upstream.failing.clear()

        # Anthropic's SDK calls the same model through /v1/messages; the upstream still sees a chat completion.
        message = anthropic_sdk(gateway, full_key["key"]).messages.create(model="qwen-upstream", max_tokens=32, system="be brief", messages=[{"role": "user", "content": "hello"}])
        assert (message.content[0].text, message.stop_reason, message.usage.input_tokens, message.usage.output_tokens) == ("hi", "end_turn", 3, 2)
        assert upstream.requests[-1]["url"] == "http://models.internal:8000/v1/chat/completions"
        assert upstream.requests[-1]["body"]["messages"] == [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hello"}]
        with anthropic_sdk(gateway, full_key["key"]).messages.stream(model="qwen-upstream", max_tokens=32, messages=[{"role": "user", "content": "hello"}]) as stream:
            assert "".join(stream.text_stream) == "hi"
            assert stream.get_final_message().usage.output_tokens == 2
        with pytest.raises(anthropic.NotFoundError) as unknown:
            anthropic_sdk(gateway, full_key["key"]).messages.create(model="gpt-4o", max_tokens=8, messages=[{"role": "user", "content": "hello"}])
        assert unknown.value.body["error"]["type"] == "not_found_error"
        # Counting and model listing are answered by the gateway itself, in the SDK's own shapes.
        counted = anthropic_sdk(gateway, full_key["key"]).messages.count_tokens(model="qwen-upstream", messages=[{"role": "user", "content": "hello"}])
        assert counted.input_tokens > 0
        assert "qwen-upstream" in [model.id for model in anthropic_sdk(gateway, full_key["key"]).models.list()]

    rows = logs(owned_engine)
    # The holder of a key can read what it has added up to; the sums are the daily ones.
    with data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
        own = gateway.get("/v1/usage", headers={"authorization": f"Bearer {full_key['key']}"}).json()
    mine = [row for row in rows if row.key_id == full_key["id"]]
    # This key holds no quota: the list of where its quotas stand is empty.
    assert (own["key"], own["quotas"]) == ({"name": "eval-runner"}, [])
    assert (own["today"]["requests"], own["today"]["total_tokens"]) == (len(mine), sum(row.total_tokens or 0 for row in mine))
    assert own["month"] == own["today"] and own["today"]["requests"] > 0
    # Calls made through an SDK name it; these two came from the OpenAI and Anthropic SDKs.
    assert {row.client for row in rows} >= {"OpenAI SDK", "Anthropic SDK"} and all(row.session_id is None for row in rows)
    assert [(row.endpoint, row.stream, row.status_code, row.error_code) for row in rows] == [
        ("chat.completions", False, 200, None),
        ("chat.completions", False, 200, None),
        ("chat.completions", True, 200, None),
        ("embeddings", False, 200, None),
        ("chat.completions", False, 403, "model_not_allowed"),
        ("embeddings", False, 403, "model_not_allowed"),
        ("chat.completions", False, 404, "model_not_found"),
        ("chat.completions", False, 404, "model_not_found"),
        ("chat.completions", False, 404, "model_unavailable"),
        ("embeddings", False, 400, "model_endpoint_mismatch"),
        ("chat.completions", False, 200, None),
        ("chat.completions", False, 502, "upstream_error"),
        ("messages", False, 200, None),
        ("messages", True, 200, None),
        ("messages", False, 404, "model_not_found"),
    ]
    rescued_row, stranded_row = rows[-5:-3]
    assert [(row.upstream_model_id, row.total_tokens) for row in rows[-3:-1]] == [(chat_id, 5), (chat_id, 5)]
    # The call is counted under the deployment that answered; the trail keeps the one that did not.
    assert rescued_row.upstream_model_id == twin_id and rescued_row.total_tokens == 5
    assert [(item["model_id"], item["provider"], item["instance_name"], item["status_code"]) for item in rescued_row.attempts] == [
        (chat_id, "VLLM", "default", 503),
        (twin_id, "OpenAI-API-Compatible", "default", 200),
    ]
    assert (stranded_row.upstream_model_id, stranded_row.attempts) == (chat_id, None)
    first, twin, streamed, embedded, denied_row = rows[:5]
    assert (first.tenant_id, first.key_id, first.key_name, first.model, first.gateway_model_id) == (owner, full_key["id"], "eval-runner", "qwen-upstream", None)
    assert (first.upstream_model_id, first.upstream_model_name, first.end_user) == (chat_id, "qwen-upstream", "job-7")
    assert (first.prompt_tokens, first.completion_tokens, first.total_tokens, first.usage_source) == (3, 2, 5, "reported")
    assert (twin.model, twin.upstream_model_id) == ("OpenAI-API-Compatible/qwen-upstream", twin_id)
    assert (streamed.model, streamed.upstream_model_id, streamed.total_tokens, streamed.usage_source) == ("VLLM/default/qwen-upstream", chat_id, 5, "reported")
    assert streamed.first_token_ms is not None
    assert (embedded.prompt_tokens, embedded.completion_tokens, embedded.total_tokens) == (4, None, 4)
    assert (denied_row.key_name, denied_row.tags, denied_row.upstream_model_id, denied_row.total_tokens, denied_row.usage_source) == ("indexing-job", {"purpose": "index"}, None, None, "unavailable")
    assert all(row.started_at.tzinfo is not None and row.duration_ms >= 0 for row in rows)
    with Session(owned_engine) as reader:
        assert reader.get(GatewayKey, full_key["id"]).last_used_at is not None

    async def health_round() -> list[HealthResult]:
        engine = create_async_engine(owned_engine.url)
        try:
            store = SqlGatewayStore(async_sessionmaker(engine, expire_on_commit=False))
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as probe_client:
                return await HealthChecker(probe_client, store, Router(), interval_seconds=300.0).run_once()
        finally:
            await engine.dispose()

    # A health check probes every callable model of owners that have a usable key, with the smallest request.
    upstream.failing.add("twin.internal")
    probes_from = len(upstream.requests)
    checked = {result.model_id: result for result in _run(health_round()) if result.tenant_id == owner}
    upstream.failing.clear()
    assert {model_id: result.status for model_id, result in checked.items()} == {chat_id: "healthy", embed_id: "healthy", twin_id: "unhealthy"}
    assert (checked[twin_id].status_code, checked[chat_id].status_code, checked[twin_id].failure_class) == (503, 200, "transient")
    probes = {item["url"]: item["body"] for item in upstream.requests[probes_from:] if "models.internal" in item["url"]}
    assert probes["http://models.internal:8000/v1/chat/completions"] == {"model": "qwen-upstream", "messages": [{"role": "user", "content": "test"}], "max_tokens": 1}
    assert probes["http://models.internal:9997/v1/embeddings"] == {"model": "bge-upstream", "input": "test"}
    # Probes are not calls: they leave no request log.
    assert len(logs(owned_engine)) == len(rows)

    with management(owned_engine, owner) as admin:
        # With health checks off the management page shows no health at all.
        assert all(item["health"] is None for item in admin.get(f"{_PREFIX}/catalog").json()["data"]["models"])
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(get_app_config().model_gateway, "health_check_interval_seconds", 300.0)
            shown = {item["model_id"]: item["health"] for item in admin.get(f"{_PREFIX}/catalog").json()["data"]["models"]}
        assert (shown[chat_id]["status"], shown[twin_id]["status"], shown[twin_id]["status_code"], shown[closed_id]) == ("healthy", "unhealthy", 503, None)
        assert (shown[twin_id]["failure_class"], shown[chat_id]["failure_class"], shown[chat_id]["source"]) == ("transient", None, "probe")
        assert "overloaded" in shown[twin_id]["error_message"] and shown[chat_id]["checked_at"]
    # The next round replaces the result instead of adding one.
    _run(health_round())
    with Session(owned_engine) as reader:
        stored_health = reader.scalars(sa.select(GatewayModelHealth).where(GatewayModelHealth.tenant_id == owner)).all()
        assert {row.model_id: row.status for row in stored_health} == {chat_id: "healthy", embed_id: "healthy", twin_id: "healthy"}

    with management(owned_engine, owner) as admin:
        requests = {item["model_id"]: item["requests_7d"] for item in admin.get(f"{_PREFIX}/catalog").json()["data"]["models"]}
        assert requests == {chat_id: 5, closed_id: 0, embed_id: 1, hosted_id: 0, twin_id: 2}
        # Renaming a key leaves history under the name it had at call time.
        assert admin.patch(f"{_PREFIX}/keys/{full_key['id']}", json={"name": "eval-runner-2", "description": "nightly evals"}).status_code == 200
        key_logs = admin.get(f"{_PREFIX}/logs", params={"key_id": full_key["id"], "outcome": "success"}).json()["data"]
        assert key_logs["total"] == 7 and {item["key_name"] for item in key_logs["items"]} == {"eval-runner"}
        assert [len(item["attempts"] or []) for item in key_logs["items"]].count(2) == 1
        assert admin.get(f"{_PREFIX}/logs", params={"outcome": "error"}).json()["data"]["total"] == 8
        by_status = {code: admin.get(f"{_PREFIX}/logs", params={"status_code": code}).json()["data"]["total"] for code in (200, 299)}
        assert by_status[200] >= 4 and by_status[299] == 0
        by_model = {item["model"]: item["total_tokens"] for item in admin.get(f"{_PREFIX}/usage", params={"group_by": "model"}).json()["data"]["items"]}
        assert (by_model["qwen-upstream"], by_model["VLLM/default/qwen-upstream"], by_model["embed-default"]) == (20, 5, 4)

        # Closing a connection closes every model in it, for every key.
        closed_catalog = admin.patch(f"{_PREFIX}/catalog/instances/{vllm}", json={"enabled": False}).json()["data"]
        assert {item["model_id"]: item["state"] for item in closed_catalog["models"] if item["instance_id"] == vllm} == {chat_id: "closed", closed_id: "closed"}
        assert admin.patch(f"{_PREFIX}/catalog/instances/missing", json={"enabled": True}).status_code == 404
    with data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
        assert sdk(gateway, connection_key["key"]).models.list().data == []
        with pytest.raises(openai.NotFoundError):
            sdk(gateway, full_key["key"]).chat.completions.create(model="VLLM/qwen-upstream", messages=[])
        # The shared name lives on in the connection that is still open.
        sdk(gateway, full_key["key"]).chat.completions.create(model="qwen-upstream", messages=hello)
        assert upstream.requests[-1]["url"] == "http://twin.internal:8000/v1/chat/completions"

    with management(owned_engine, owner) as admin:
        assert admin.patch(f"{_PREFIX}/catalog/instances/{vllm}", json={"enabled": True}).status_code == 200
        # A new default applies to models registered later; the ones that exist keep their state.
        assert admin.patch(f"{_PREFIX}/settings", json={"new_models_enabled": False}).json()["data"]["new_models_enabled"] is False
    with Session(owned_engine) as db:
        later_id = register_model(db, owner, "VLLM", "qwen-later", "chat", "http://models.internal:8000", "upstream-secret")
        db.commit()
    with management(owned_engine, owner) as admin:
        models = {item["model_id"]: item for item in admin.get(f"{_PREFIX}/catalog").json()["data"]["models"]}
        assert (models[hosted_id]["enabled"], models[hosted_id]["enabled_by_default"]) == (True, False)
        assert (models[chat_id]["state"], models[later_id]["state"], models[later_id]["enabled_by_default"]) == ("callable", "closed", True)
        # Switching back reports the new default, and the model registered meanwhile stays closed.
        reopened = admin.patch(f"{_PREFIX}/settings", json={"new_models_enabled": True}).json()["data"]
        later = next(item for item in reopened["models"] if item["model_id"] == later_id)
        assert (reopened["new_models_enabled"], later["state"], later["enabled_by_default"]) == (True, "closed", False)

        # Rotation gives the key a new secret; everything else about it stays.
        rotated = admin.post(f"{_PREFIX}/keys/{narrow_key['id']}/rotate", json={"grace_period_seconds": 3600}).json()["data"]
        assert (rotated["id"], rotated["name"], rotated["allowed_model_ids"]) == (narrow_key["id"], "indexing-job", [embed_id])
        assert rotated["key"] != narrow_key["key"] and rotated["rotated_at"] and rotated["previous_key_expires_at"]
        assert rotated["key"] not in json.dumps(admin.get(f"{_PREFIX}/keys").json()["data"])
        assert admin.post(f"{_PREFIX}/keys/{narrow_key['id']}/rotate", json={"grace_period_seconds": -1}).status_code in (400, 422)
        assert admin.post(f"{_PREFIX}/keys/missing/rotate", json={}).status_code == 404
    with data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
        # During the grace period the old secret and the new one both work.
        for secret in (narrow_key["key"], rotated["key"]):
            assert [model.id for model in sdk(gateway, secret).models.list().data] == ["embed-default"]
    with management(owned_engine, owner) as admin:
        # Without a grace period every earlier secret stops at once, the one still in its grace period included.
        latest = admin.post(f"{_PREFIX}/keys/{narrow_key['id']}/rotate", json={}).json()["data"]
        assert latest["previous_key_expires_at"] is None
    with data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
        for secret in (narrow_key["key"], rotated["key"]):
            with pytest.raises(openai.AuthenticationError) as replaced:
                sdk(gateway, secret).models.list()
            assert replaced.value.code == "invalid_api_key"
        assert [model.id for model in sdk(gateway, latest["key"]).models.list().data] == ["embed-default"]
    narrow_key = {**narrow_key, "key": latest["key"]}

    with management(owned_engine, owner) as admin:
        # Lifecycle: disable, revoke; a revoked key cannot be changed again.
        assert admin.patch(f"{_PREFIX}/keys/{narrow_key['id']}", json={"status": "disabled"}).json()["data"]["status"] == "disabled"
        assert admin.post(f"{_PREFIX}/keys/{empty_key['id']}/revoke").json()["data"]["status"] == "revoked"
        assert admin.patch(f"{_PREFIX}/keys/{empty_key['id']}", json={"status": "active"}).status_code == 409
        assert admin.post(f"{_PREFIX}/keys/{empty_key['id']}/rotate", json={}).status_code == 409
        assert admin.patch(f"{_PREFIX}/keys/missing", json={"name": "x"}).status_code == 404
    with Session(owned_engine) as db:
        # An expiry in the past cannot be set through the API; age the key directly.
        db.execute(sa.update(GatewayKey).where(GatewayKey.id == full_key["id"]).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        db.commit()

    with data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
        for key, code in ((narrow_key["key"], "api_key_disabled"), (empty_key["key"], "api_key_disabled"), (full_key["key"], "api_key_expired")):
            with pytest.raises(openai.AuthenticationError) as refused:
                sdk(gateway, key).models.list()
            assert refused.value.code == code

    async def blocking_references(model_id: int) -> list[dict[str, Any]]:
        engine = create_async_engine(owned_engine.url)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                rows = [row for row in await model_provider_service.models_for_owner(db, owner) if row[0].id == model_id]
                return [dict(item) for item in await collect_blocking_model_references(db, rows)]
        finally:
            await engine.dispose()

    # Being open in the gateway, or named in a key, does not keep a model from being deleted.
    assert _run(blocking_references(embed_id)) == []
    assert _run(blocking_references(chat_id)) == []


def test_a_name_that_is_no_model_is_served_by_the_model_the_owners_rule_names(owned_engine: Engine) -> None:
    """Claude Code calls models by Claude names unless it is told others; a rule says which model each stands for."""
    owner = uuid.uuid4().hex
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        register_model(db, owner, "VLLM", "qwen-max", "chat", "http://models.internal:8000", "upstream-secret")
        register_model(db, owner, "VLLM", "qwen-flash", "chat", "http://models.internal:8000", "upstream-secret")
        db.commit()
    hello = [{"role": "user", "content": "hello"}]
    rules = [{"pattern": "claude-opus*", "model": "qwen-max"}, {"pattern": "claude-*", "model": "qwen-flash"}]

    with management(owned_engine, owner) as admin:
        assert admin.get(f"{_PREFIX}/catalog").json()["data"]["model_routes"] == []
        # A rule has to lead to a model, and a pattern is a name with stars in it.
        assert admin.patch(f"{_PREFIX}/settings", json={"model_routes": [{"pattern": "claude-*", "model": "no-such-model"}]}).status_code == 400
        assert admin.patch(f"{_PREFIX}/settings", json={"model_routes": [{"pattern": "has space", "model": "qwen-max"}]}).status_code in (400, 422)
        saved = admin.patch(f"{_PREFIX}/settings", json={"model_routes": rules}).json()["data"]
        assert (saved["model_routes"], saved["new_models_enabled"]) == (rules, True)
        # Each setting changes alone.
        assert admin.patch(f"{_PREFIX}/settings", json={"new_models_enabled": True}).json()["data"]["model_routes"] == rules
        key = admin.post(f"{_PREFIX}/keys", json={"name": "claude-code", "allow_all_models": True}).json()["data"]

    with data_plane(owned_engine, httpx.MockTransport(_Upstream())) as gateway:
        caller = sdk(gateway, key["key"])
        for name in ("claude-opus-5-5", "claude-haiku-5-5", "qwen-flash"):
            assert caller.chat.completions.create(model=name, messages=hello).choices[0].message.content == "hi"
        with pytest.raises(openai.NotFoundError):
            caller.chat.completions.create(model="gpt-5", messages=hello)

    # The log keeps the name the caller used and says which model answered.
    assert [(row.model, row.upstream_model_name, row.status_code) for row in logs(owned_engine) if row.key_id == key["id"]] == [
        ("claude-opus-5-5", "qwen-max", 200),
        ("claude-haiku-5-5", "qwen-flash", 200),
        ("qwen-flash", "qwen-flash", 200),
        ("gpt-5", None, 404),
    ]
    with management(owned_engine, owner) as admin:
        assert admin.patch(f"{_PREFIX}/settings", json={"model_routes": []}).json()["data"]["model_routes"] == []
    with data_plane(owned_engine, httpx.MockTransport(_Upstream())) as gateway, pytest.raises(openai.NotFoundError):
        sdk(gateway, key["key"]).chat.completions.create(model="claude-opus-5-5", messages=hello)


def test_the_calls_of_a_client_session_are_summed_up_for_the_owner(owned_engine: Engine) -> None:
    """A coding agent names its session on every call; the owner sees each session as one row."""
    owner, stranger = uuid.uuid4().hex, uuid.uuid4().hex
    with Session(owned_engine) as db:
        db.add_all([tenant(owner), tenant(stranger)])
        register_model(db, owner, "VLLM", "qwen-max", "chat", "http://models.internal:8000", "upstream-secret")
        db.commit()
    with management(owned_engine, owner) as admin:
        laptop = admin.post(f"{_PREFIX}/keys", json={"name": "laptop", "allow_all_models": True}).json()["data"]
        runner = admin.post(f"{_PREFIX}/keys", json={"name": "ci", "allow_all_models": True}).json()["data"]
    claude = {"user-agent": "claude-cli/2.1.335 (external, sdk-cli)", "x-claude-code-session-id": "session-a"}
    codex = {"user-agent": "codex_exec/0.172.0 (Windows 10.0.22631; x86_64)", "session-id": "session-b"}

    with data_plane(owned_engine, httpx.MockTransport(_Upstream())) as gateway:

        def call(key: dict[str, Any], model: str = "qwen-max", **headers: str) -> int:
            body = {"model": model, "messages": [{"role": "user", "content": "hello"}]}
            return gateway.post("/v1/chat/completions", headers={"authorization": f"Bearer {key['key']}", **headers}, json=body).status_code

        assert [call(laptop, **claude) for _ in range(3)] == [200, 200, 200]
        # A call that fails is part of its session too.
        assert call(laptop, "no-such-model", **claude) == 404
        # A call that names no session belongs to none.
        assert call(laptop) == 200
        assert [call(runner, **codex) for _ in range(2)] == [200, 200]

    with management(owned_engine, owner) as admin:
        page = admin.get(f"{_PREFIX}/sessions").json()["data"]
        assert (page["total"], page["page"], [item["session_id"] for item in page["items"]]) == (2, 1, ["session-b", "session-a"])
        newest, older = page["items"]
        assert (newest["client"], newest["client_version"], newest["key_id"], newest["key_name"], newest["requests"], newest["errors"]) == ("Codex", "0.172.0", runner["id"], "ci", 2, 0)
        assert (older["client"], older["client_version"], older["key_name"], older["requests"], older["errors"], older["models"]) == ("Claude Code", "2.1.335", "laptop", 4, 1, ["qwen-max"])
        # Three answered calls of 3 + 2 tokens each; the refused one has no usage and adds nothing.
        assert (older["prompt_tokens"], older["completion_tokens"], older["total_tokens"], older["cache_read_input_tokens"]) == (9, 6, 15, 0)
        assert older["started_at"] <= older["last_at"] <= newest["last_at"] and older["duration_ms"] >= 0
        by_session = {row.session_id for row in logs(owned_engine) if row.tenant_id == owner}
        assert by_session == {"session-a", "session-b", None}

        assert [item["session_id"] for item in admin.get(f"{_PREFIX}/sessions", params={"client": "Codex"}).json()["data"]["items"]] == ["session-b"]
        assert [item["session_id"] for item in admin.get(f"{_PREFIX}/sessions", params={"key_id": laptop["id"]}).json()["data"]["items"]] == ["session-a"]
        second = admin.get(f"{_PREFIX}/sessions", params={"page_size": 1, "page": 2}).json()["data"]
        assert (second["total"], [item["session_id"] for item in second["items"]]) == (2, ["session-a"])
        assert admin.get(f"{_PREFIX}/sessions", params={"end": "2020-01-01T00:00:00Z"}).json()["data"] == {"items": [], "total": 0, "page": 1, "page_size": 50}
        # The session's own calls are one filter away.
        assert admin.get(f"{_PREFIX}/logs", params={"session_id": "session-a"}).json()["data"]["total"] == 4
    with management(owned_engine, stranger) as admin:
        assert admin.get(f"{_PREFIX}/sessions").json()["data"]["total"] == 0


def test_a_vision_only_registration_is_served_as_a_chat_model(owned_engine: Engine) -> None:
    owner = uuid.uuid4().hex
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        # Registered the way the vision drivers need it: no chat capability at all.
        vision_id = register_model(db, owner, "Xinference", "qwen-vl", "image2text", "http://vision.internal:9997", "x")
        reader_id = register_model(db, owner, "Xinference", "a-reader", "ocr", "http://vision.internal:9997", "x")
        db.commit()
    upstream = _Upstream()
    picture = "data:image/png;base64,iVBORw0KGgo="
    question = [{"role": "user", "content": [{"type": "text", "text": "what is this?"}, {"type": "image_url", "image_url": {"url": picture}}]}]

    with management(owned_engine, owner) as admin:
        models = {item["model_id"]: item for item in admin.get(f"{_PREFIX}/catalog").json()["data"]["models"]}
        vision = models[vision_id]
        assert (vision["model_types"], vision["servable_types"], vision["supports_vision"], vision["state"], vision["reason"]) == (["image2text"], ["chat"], True, "callable", None)
        assert (models[reader_id]["servable_types"], models[reader_id]["supports_vision"], models[reader_id]["reason"]) == ([], False, "endpoint_not_supported")
        key = admin.post(f"{_PREFIX}/keys", json={"name": "vision", "allow_all_models": True}).json()["data"]

    with data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
        client = sdk(gateway, key["key"])
        (listed,) = client.models.list().data
        assert (listed.id, listed.to_dict()["architecture"]) == ("qwen-vl", {"modality": "text+image->text", "input_modalities": ["text", "image"], "output_modalities": ["text"]})

        completion = client.chat.completions.create(model="qwen-vl", messages=question)  # type: ignore[arg-type]
        assert completion.choices[0].message.content == "hi"
        assert upstream.requests[-1] == {"url": "http://vision.internal:9997/v1/chat/completions", "authorization": None, "body": {"model": "qwen-vl", "messages": question}}

        # Anthropic's image block arrives upstream as the same chat-completions image part.
        source = {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}
        message = anthropic_sdk(gateway, key["key"]).messages.create(
            model="qwen-vl", max_tokens=32, messages=[{"role": "user", "content": [{"type": "image", "source": source}, {"type": "text", "text": "what is this?"}]}]
        )
        assert message.content[0].text == "hi"
        sent = upstream.requests[-1]["body"]["messages"][-1]["content"]
        assert [part["type"] for part in sent] == ["image_url", "text"] and sent[0]["image_url"]["url"] == picture

        forwarded = len(upstream.requests)
        with pytest.raises(openai.BadRequestError) as mismatch:
            client.embeddings.create(model="qwen-vl", input="x")
        assert mismatch.value.code == "model_endpoint_mismatch"
        assert len(upstream.requests) == forwarded

    async def health_round() -> list[HealthResult]:
        engine = create_async_engine(owned_engine.url)
        try:
            store = SqlGatewayStore(async_sessionmaker(engine, expire_on_commit=False))
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as probe_client:
                return await HealthChecker(probe_client, store, Router(), interval_seconds=300.0).run_once()
        finally:
            await engine.dispose()

    # The probe of a vision model is the plain chat probe: text only, one token.
    assert [(result.model_id, result.status) for result in _run(health_round()) if result.tenant_id == owner] == [(vision_id, "healthy")]
    assert upstream.requests[-1]["url"] == "http://vision.internal:9997/v1/chat/completions"
    assert upstream.requests[-1]["body"]["max_tokens"] == 1 and isinstance(upstream.requests[-1]["body"]["messages"][0]["content"], str)

    rows = [row for row in logs(owned_engine) if row.tenant_id == owner]
    assert [(row.endpoint, row.status_code, row.upstream_model_id, row.error_code) for row in rows] == [
        ("chat.completions", 200, vision_id, None),
        ("messages", 200, vision_id, None),
        ("embeddings", 400, None, "model_endpoint_mismatch"),
    ]


def test_rerank_models_are_served_on_the_rerank_endpoint(owned_engine: Engine) -> None:
    owner = uuid.uuid4().hex
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        plain_id = register_model(db, owner, "Xinference", "bge-reranker", "rerank", "http://rerank.internal:9997", "x")
        native_id = register_model(db, owner, "Tongyi-Qianwen", "gte-rerank-v2", "rerank", "", "dashscope-secret")
        chat_id = register_model(db, owner, "Xinference", "qwen-chat", "chat", "http://rerank.internal:9997", "x")
        db.commit()
    upstream = _Upstream()
    request = {"query": "what is a gateway?", "documents": ["a fruit", "a relay"], "top_n": 2}

    with management(owned_engine, owner) as admin:
        models = {item["model_id"]: item for item in admin.get(f"{_PREFIX}/catalog").json()["data"]["models"]}
        assert [(models[item]["servable_types"], models[item]["state"]) for item in (plain_id, native_id)] == [(["rerank"], "callable")] * 2
        key = admin.post(f"{_PREFIX}/keys", json={"name": "rerank", "allowed_model_ids": [plain_id, native_id, chat_id]}).json()["data"]["key"]

    with data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
        auth = {"authorization": f"Bearer {key}"}
        architectures = {model.id: model.to_dict()["architecture"]["modality"] for model in sdk(gateway, key).models.list().data}
        assert architectures == {"bge-reranker": "text->scores", "gte-rerank-v2": "text->scores", "qwen-chat": "text->text"}

        plain = gateway.post("/v1/rerank", headers=auth, json={"model": "bge-reranker", **request})
        assert (plain.status_code, [item["index"] for item in plain.json()["results"]]) == (200, [1, 0])
        assert upstream.requests[-1] == {"url": "http://rerank.internal:9997/v1/rerank", "authorization": None, "body": {"model": "bge-reranker", **request}}

        # The same request reaches DashScope's native service in its own shape and comes back in the caller's.
        native = gateway.post("/v1/rerank", headers=auth, json={"model": "gte-rerank-v2", **request})
        assert (native.status_code, native.json()["results"][0], native.json()["usage"]) == (200, {"index": 1, "relevance_score": 0.8}, {"total_tokens": 9})
        assert upstream.requests[-1] == {
            "url": "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank",
            "authorization": "Bearer dashscope-secret",
            "body": {"model": "gte-rerank-v2", "input": {"query": request["query"], "documents": request["documents"]}, "parameters": {"top_n": 2}},
        }

        forwarded = len(upstream.requests)
        assert gateway.post("/v1/rerank", headers=auth, json={"model": "qwen-chat", **request}).json()["error"]["code"] == "model_endpoint_mismatch"
        assert len(upstream.requests) == forwarded

    rows = [row for row in logs(owned_engine) if row.tenant_id == owner]
    assert [(row.endpoint, row.status_code, row.upstream_model_id, row.prompt_tokens, row.total_tokens, row.usage_source) for row in rows] == [
        ("rerank", 200, plain_id, 7, 7, "reported"),
        ("rerank", 200, native_id, None, 9, "reported"),
        ("rerank", 400, None, None, None, "unavailable"),
    ]


def test_image_models_are_served_on_the_images_endpoint_logged_with_their_cost_and_never_probed(owned_engine: Engine) -> None:
    owner = uuid.uuid4().hex
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        image_id = register_model(db, owner, "OpenAI", "gpt-image-2", "image_generation", "", "openai-secret")
        # A provider gets image relaying with its own address rule; until then its image models are listed, not served.
        elsewhere_id = register_model(db, owner, "SILICONFLOW", "an-image-model", "image_generation", "", "x")
        chat_id = register_model(db, owner, "Xinference", "qwen-chat", "chat", "http://chat.internal:9997", "x")
        db.commit()
    usage = {
        "input_tokens": 12,
        "input_tokens_details": {"text_tokens": 12, "image_tokens": 0},
        "output_tokens": 272,
        "output_tokens_details": {"image_tokens": 272, "text_tokens": 0},
        "total_tokens": 284,
    }
    # An edit reads its images, which the service counts in tokens of their own.
    edit_usage = {**usage, "input_tokens": 350, "input_tokens_details": {"text_tokens": 30, "image_tokens": 320}, "total_tokens": 622}
    said = {"size": "1024x1024", "quality": "low", "output_format": "png"}
    completed = b"event: image_generation.completed\ndata: " + json.dumps({"type": "image_generation.completed", "b64_json": "A" * (2 << 20), **said, "usage": usage}).encode() + b"\n\n"
    requests: list[dict[str, Any]] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/images/edits"):
            # A form, whose parts the unit tests compare one by one.
            requests.append({"url": str(request.url), "authorization": request.headers.get("authorization"), "body": request.content})
            return httpx.Response(200, json={"created": 1, "data": [{"b64_json": "aGk="}], **said, "usage": edit_usage})
        body = json.loads(request.content)
        requests.append({"url": str(request.url), "authorization": request.headers.get("authorization"), "body": body})
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={
                    "id": "c1",
                    "object": "chat.completion",
                    "created": 1,
                    "model": body["model"],
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
                },
            )
        if body.get("stream"):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Chunks([completed[index : index + 65536] for index in range(0, len(completed), 65536)]))
        return httpx.Response(200, json={"created": 1, "data": [{"b64_json": "aGk="}], **said, "usage": usage})

    with management(owned_engine, owner) as admin:
        models = {item["model_id"]: item for item in admin.get(f"{_PREFIX}/catalog").json()["data"]["models"]}
        # OpenAI's image models are also given images to work from, on an endpoint of its own.
        assert (models[image_id]["servable_types"], models[image_id]["endpoints"], models[image_id]["state"]) == (["image_generation"], ["images.generations", "images.edits"], "callable")
        # What its image tokens cost is listed with the price: the text output rate alone would read as free.
        listed = default_table().lookup("OpenAI", "gpt-image-2")
        assert models[image_id]["pricing"]["output_cost_per_image_token"] == float(listed.base.output_image) > models[image_id]["pricing"]["output_cost_per_token"]
        assert models[image_id]["pricing"]["input_cost_per_image_token"] == float(listed.base.input_image)
        assert (models[elsewhere_id]["state"], models[elsewhere_id]["reason"]) == ("unavailable", "endpoint_not_supported")
        key = admin.post(f"{_PREFIX}/keys", json={"name": "images", "allowed_model_ids": [image_id, chat_id]}).json()["data"]["key"]

    asked = {"prompt": "a red square", "size": "1024x1024", "quality": "low"}
    with data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
        client = sdk(gateway, key)
        architectures = {model.id: model.to_dict()["architecture"]["modality"] for model in client.models.list().data}
        assert architectures == {"gpt-image-2": "text+image->image", "qwen-chat": "text->text"}

        made = client.images.generate(model="gpt-image-2", **asked)  # type: ignore[call-overload]
        assert (made.data[0].b64_json, made.size, made.usage.total_tokens, made.usage.output_tokens_details.image_tokens) == ("aGk=", "1024x1024", 284, 272)
        assert requests[-1] == {"url": "https://api.openai.com/v1/images/generations", "authorization": "Bearer openai-secret", "body": {"model": "gpt-image-2", **asked}}

        events = list(client.images.generate(model="gpt-image-2", stream=True, **asked))  # type: ignore[call-overload]
        assert [(event.type, len(event.b64_json), event.usage.total_tokens) for event in events] == [("image_generation.completed", 2 << 20, 284)]

        picture = b"\x89PNG\r\n\x1a\n" + bytes(range(256))
        edited = client.images.edit(model="gpt-image-2", image=("square.png", picture, "image/png"), prompt="make it blue", quality="low")
        assert (edited.data[0].b64_json, edited.usage.total_tokens, edited.usage.input_tokens_details.image_tokens) == ("aGk=", 622, 320)
        assert (requests[-1]["url"], requests[-1]["authorization"]) == ("https://api.openai.com/v1/images/edits", "Bearer openai-secret")
        # The picture as it was sent, under the name the service knows the model by.
        assert picture in requests[-1]["body"] and b'name="model"\r\n\r\ngpt-image-2\r\n' in requests[-1]["body"]

        forwarded = len(requests)
        with pytest.raises(openai.BadRequestError) as mismatch:
            client.images.generate(model="qwen-chat", prompt="a red square")
        assert mismatch.value.code == "model_endpoint_mismatch"
        assert len(requests) == forwarded

    async def health_round() -> list[HealthResult]:
        engine = create_async_engine(owned_engine.url)
        try:
            store = SqlGatewayStore(async_sessionmaker(engine, expire_on_commit=False))
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as probe_client:
                return await HealthChecker(probe_client, store, Router(), interval_seconds=300.0).run_once()
        finally:
            await engine.dispose()

    # A round asks every other model for one token; asking an image model would be buying an image each time.
    assert [(result.model_id, result.status) for result in _run(health_round()) if result.tenant_id == owner] == [(chat_id, "healthy")]
    assert [request["url"] for request in requests[forwarded:]] == ["http://chat.internal:9997/v1/chat/completions"]

    # The bundled cost map's price: the text read at the text rate, the image made at the image rate.
    price = default_table().lookup("OpenAI", "gpt-image-2")
    assert price is not None
    cost = price.cost(12, 272, input_image_tokens=0, output_image_tokens=272)
    assert cost > 272 * price.base.input
    details = {**said, "generated_images": 1, "input_tokens_details": usage["input_tokens_details"], "output_tokens_details": usage["output_tokens_details"]}
    # The images an edit read are charged at the image input rate, and their number is kept from the request.
    edit_cost = price.cost(350, 272, input_image_tokens=320, output_image_tokens=272)
    assert edit_cost == cost + 18 * price.base.input + 320 * price.base.input_image
    edit_details = {**details, "input_images": 1, "input_tokens_details": edit_usage["input_tokens_details"]}
    rows = [row for row in logs(owned_engine) if row.tenant_id == owner]
    assert [
        (row.endpoint, row.stream, row.status_code, row.upstream_model_id, row.prompt_tokens, row.completion_tokens, row.total_tokens, row.usage_source, row.cost, row.usage_details) for row in rows
    ] == [
        ("images.generations", False, 200, image_id, 12, 272, 284, "reported", cost, details),
        ("images.generations", True, 200, image_id, 12, 272, 284, "reported", cost, details),
        ("images.edits", False, 200, image_id, 350, 272, 622, "reported", edit_cost, edit_details),
        ("images.generations", False, 400, None, None, None, None, "unavailable", None, None),
    ]


def test_speech_is_transcribed_from_recordings_and_live_and_logged_with_the_seconds_it_cost(owned_engine: Engine) -> None:
    owner = uuid.uuid4().hex
    service = Service(key="speech-secret")
    recordings: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        recordings.append(request)
        return httpx.Response(200, json={"text": "Ship it on Tuesday.", "languages": [{"code": "en"}], "usage": {"type": "duration", "seconds": 8}})

    with listening_in_a_thread(service) as root:
        with Session(owned_engine) as db:
            db.add(tenant(owner))
            file_id = register_model(db, owner, "OpenAI", "gpt-transcribe", "speech2text", root, "speech-secret")
            live_id = register_model(db, owner, "OpenAI", "gpt-live-transcribe", "speech2text", root, "speech-secret", instance_name="live")
            leaving_id = register_model(db, owner, "OpenAI", "whisper-1", "speech2text", root, "speech-secret", instance_name="old")
            db.commit()

        with management(owned_engine, owner) as admin:
            models = {item["model_id"]: item for item in admin.get(f"{_PREFIX}/catalog").json()["data"]["models"]}
            assert (models[file_id]["servable_types"], models[file_id]["endpoints"], models[file_id]["state"]) == (["speech2text"], ["audio.transcriptions", "realtime"], "callable")
            assert (models[live_id]["endpoints"], models[live_id]["state"]) == (["realtime"], "callable")
            assert (models[file_id]["pricing"]["cost_per_second"], models[file_id]["pricing"]["input_cost_per_token"]) == (7.5e-05, None)
            key = admin.post(f"{_PREFIX}/keys", json={"name": "speech", "allowed_model_ids": [file_id, live_id, leaving_id]}).json()["data"]["key"]

        with data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
            client = sdk(gateway, key)
            # The three take audio alike; the list says where each is called, and until when.
            leaves = default_table().shutdown_date("OpenAI", "whisper-1")
            assert leaves is not None
            assert {model.id: (model.to_dict()["architecture"]["modality"], model.to_dict()["endpoints"], model.shutdown_date) for model in client.models.list().data} == {
                "gpt-transcribe": ("audio->transcription", ["/v1/audio/transcriptions", "/v1/realtime"], None),
                "gpt-live-transcribe": ("audio->transcription", ["/v1/realtime"], None),
                "whisper-1": ("audio->transcription", ["/v1/audio/transcriptions"], leaves),
            }

            sound = b"RIFF" + bytes(range(256))
            heard = client.audio.transcriptions.create(model="gpt-transcribe", file=("order.wav", sound, "audio/wav"))
            assert (heard.text, heard.usage.seconds) == ("Ship it on Tuesday.", 8)
            assert (str(recordings[0].url), recordings[0].headers["authorization"], sound in recordings[0].content) == (f"{root}/audio/transcriptions", "Bearer speech-secret", True)

            # A model for live audio is not asked for a recording it would answer with 404.
            with pytest.raises(openai.BadRequestError) as mismatch:
                client.audio.transcriptions.create(model="gpt-live-transcribe", file=("order.wav", sound, "audio/wav"))
            assert (mismatch.value.code, len(recordings)) == ("model_endpoint_mismatch", 1)

        # A live session needs the server the data plane runs on: the in-process client cancels the call when it leaves.
        settings = ModelGatewayConfig(**{"enabled": True, **QUIET, "http_port": 0})
        store = SqlGatewayStore(async_sessionmaker(create_async_engine(owned_engine.url, poolclass=NullPool), expire_on_commit=False))
        with served(create_app(store=store, config=settings), settings) as port:
            with openai.OpenAI(api_key=key, base_url=f"http://127.0.0.1:{port}/v1").realtime.connect(extra_query={"intent": "transcription"}) as session:
                session.session.update(session={"type": "transcription", "audio": {"input": {"transcription": {"model": "gpt-live-transcribe"}, "turn_detection": None}}})
                for _ in range(3):
                    session.input_audio_buffer.append(audio=PIECE)
                session.input_audio_buffer.commit()
                heard_live = next(event for event in session if event.type == "conversation.item.input_audio_transcription.completed")
                assert heard_live.usage.seconds == 3
        assert service.models == ["gpt-live-transcribe"]

        async def health_round() -> list[HealthResult]:
            engine = create_async_engine(owned_engine.url)
            try:
                store = SqlGatewayStore(async_sessionmaker(engine, expire_on_commit=False))
                async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as probe_client:
                    return await HealthChecker(probe_client, store, Router(), interval_seconds=300.0).run_once()
            finally:
                await engine.dispose()

        assert {(result.model_id, result.status) for result in _run(health_round()) if result.tenant_id == owner} == {(file_id, "healthy"), (live_id, "healthy"), (leaving_id, "healthy")}

    per_second = {name: default_table().lookup("OpenAI", name).per_second for name in ("gpt-transcribe", "gpt-live-transcribe")}
    file_cost, live_cost = 8 * per_second["gpt-transcribe"], 3 * per_second["gpt-live-transcribe"]
    rows = [row for row in logs(owned_engine) if row.tenant_id == owner]
    assert [(row.endpoint, row.stream, row.status_code, row.upstream_model_id, row.total_tokens, row.usage_source, row.usage_details) for row in rows] == [
        ("audio.transcriptions", False, 200, file_id, None, "reported", {"audio_seconds": 8, "audio_bytes": len(sound)}),
        # What the request says of its recording is kept for a call that was refused as well.
        ("audio.transcriptions", False, 400, None, None, "unavailable", {"audio_bytes": len(sound)}),
        ("realtime", True, 200, live_id, None, "reported", {"audio_seconds": 3}),
    ]
    assert [rows[0].cost, rows[1].cost, rows[2].cost] == [pytest.approx(file_cost), None, pytest.approx(live_cost)]
    with Session(owned_engine) as reader:
        daily = {row.model_id: row for row in reader.scalars(sa.select(GatewayDailyUsage).where(GatewayDailyUsage.tenant_id == owner)) if row.model_id}
    assert {model_id: (row.endpoint, row.spend, row.usage_unknown_requests) for model_id, row in daily.items()} == {
        file_id: ("audio.transcriptions", pytest.approx(file_cost), 0),
        live_id: ("realtime", pytest.approx(live_cost), 0),
    }


def test_a_text_is_read_aloud_by_a_model_in_a_session_and_by_one_on_the_endpoint(owned_engine: Engine) -> None:
    owner = uuid.uuid4().hex
    service = SpeechService(key="voice-secret")
    asked: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, headers={"content-type": "audio/mpeg"}, stream=_Chunks([b"\xff\xf3", b"sound"]))

    text = "Ship it on Tuesday."
    with listening_in_a_thread(service) as root:
        with Session(owned_engine) as db:
            db.add(tenant(owner))
            mini_id = register_model(db, owner, "OpenAI", "gpt-realtime-2.1-mini", "tts", root, "voice-secret")
            own_id = register_model(db, owner, "Xinference", "kokoro", "tts", "http://voices.internal:9997", "x")
            db.commit()

        with management(owned_engine, owner) as admin:
            models = {item["model_id"]: item for item in admin.get(f"{_PREFIX}/catalog").json()["data"]["models"]}
            for model_id in (mini_id, own_id):
                assert (models[model_id]["servable_types"], models[model_id]["endpoints"], models[model_id]["state"]) == (["tts"], ["audio.speech"], "callable")
            shown = models[mini_id]["pricing"]
            assert (shown["input_cost_per_token"], shown["output_cost_per_token"], shown["output_cost_per_audio_token"], shown["input_cost_per_character"]) == (6e-07, 2.4e-06, 2e-05, None)
            key = admin.post(f"{_PREFIX}/keys", json={"name": "voices", "allowed_model_ids": [mini_id, own_id]}).json()["data"]["key"]

        with data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
            client = sdk(gateway, key)
            assert {model.id: model.to_dict()["architecture"]["modality"] for model in client.models.list().data} == {"gpt-realtime-2.1-mini": "text->speech", "kokoro": "text->speech"}
            sound = client.audio.speech.create(model="gpt-realtime-2.1-mini", voice="marin", input=text, response_format="pcm").read()
            assert len(sound) == 2 * 2400 * len(text) and service.texts == [text]
            assert client.audio.speech.create(model="kokoro", voice="af_heart", input=text).read() == b"\xff\xf3sound"
            assert (str(asked[0].url), json.loads(asked[0].content)) == ("http://voices.internal:9997/v1/audio/speech", {"model": "kokoro", "voice": "af_heart", "input": text})
            # One is not asked on the other's endpoint, and a model that speaks does not chat.
            with pytest.raises(openai.BadRequestError) as mismatch:
                client.chat.completions.create(model="gpt-realtime-2.1-mini", messages=[{"role": "user", "content": "hi"}])
            assert (mismatch.value.code, len(asked), len(service.handshakes)) == ("model_endpoint_mismatch", 1, 1)

    price = default_table().lookup("OpenAI", "gpt-realtime-2.1-mini")
    assert price is not None
    spoken = 2 * len(text)
    cost = price.cost(100, spoken + 10, output_audio_tokens=spoken)
    rows = [row for row in logs(owned_engine) if row.tenant_id == owner]
    assert [(row.endpoint, row.stream, row.status_code, row.upstream_model_id, row.total_tokens, row.usage_source) for row in rows] == [
        ("audio.speech", False, 200, mini_id, spoken + 110, "reported"),
        ("audio.speech", False, 200, own_id, None, "unavailable"),
        ("chat.completions", False, 400, None, None, "unavailable"),
    ]
    assert rows[0].cost == pytest.approx(cost) and rows[1].cost is None
    assert (rows[0].usage_details["input_characters"], rows[0].usage_details["audio_seconds"]) == (len(text), pytest.approx(0.1 * len(text)))
    assert rows[1].usage_details == {"input_characters": len(text)}
    assert text not in repr([row.to_dict() for row in rows])


def test_a_volcengine_image_model_is_relayed_with_arks_own_fields_and_charged_by_the_image(owned_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = uuid.uuid4().hex
    seedream = "doubao-seedream-5-5-261028"
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        # The connection stores the endpoint of its chat model beside the key: neither the key's envelope nor the
        # endpoint goes to Ark with an image request.
        image_id = register_model(db, owner, "VolcEngine", seedream, "image_generation", "", json.dumps({"ark_api_key": "ark-secret", "endpoint_id": "ep-chat"}))
        chat_id = register_model(db, owner, "VolcEngine", "doubao-chat", "chat", "", "ark-secret", instance_name="chat")
        db.commit()
    # Seedream 5.5 as LiteLLM's cost map lists it; the map bundled with the pinned ``litellm`` predates the model.
    listed = {
        "litellm_provider": "volcengine",
        "mode": "image_generation",
        "output_cost_per_image": 0.032857143,
        "output_cost_per_image_1K": 0.018571429,
        "output_cost_per_image_2K": 0.032857143,
        "input_cost_per_image": 0.007142857,
    }
    monkeypatch.setattr(pricing, "_installed", PriceTable({f"volcengine/{seedream}": listed}))
    requests: list[dict[str, Any]] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append({"url": str(request.url), "authorization": request.headers.get("authorization"), "body": body})
        if body.get("layer_decomposition"):
            data = [{"b64_json": "aGk=", "size": "2048x2048", "z_index": 0, "background": "opaque"}, {"b64_json": "aGk=", "size": "612x408", "z_index": 1, "background": "transparent", "name": "kite"}]
            return httpx.Response(200, json={"model": seedream, "created": 1, "data": data, "usage": {"input_images": 1, "generated_images": 2, "output_tokens": 17360, "total_tokens": 17360}})
        size = {"1K": "1024x1024", "2K": "2048x2048"}[body["size"]]
        usage = {"generated_images": 1, "output_tokens": 4096, "total_tokens": 4096, **({"input_images": len(body["image"])} if "image" in body else {})}
        return httpx.Response(200, json={"model": seedream, "created": 1, "data": [{"b64_json": "aGk=", "size": size, "background": "opaque"}], "usage": usage})

    with management(owned_engine, owner) as admin:
        models = {item["model_id"]: item for item in admin.get(f"{_PREFIX}/catalog").json()["data"]["models"]}
        assert (models[image_id]["servable_types"], models[image_id]["endpoints"], models[image_id]["state"]) == (["image_generation"], ["images.generations"], "callable")
        # Priced by the image: no price per token is shown, and the two steps are.
        shown = models[image_id]["pricing"]
        assert (shown["input_cost_per_token"], shown["output_cost_per_token"], shown["input_cost_per_image"], shown["output_cost_per_image"]) == (None, None, 0.007142857, [0.018571429, 0.032857143])
        # Its chat models are reached by an endpoint the gateway does not resolve.
        assert (models[chat_id]["state"], models[chat_id]["reason"]) == ("unavailable", "endpoint_not_supported")
        key = admin.post(f"{_PREFIX}/keys", json={"name": "images", "allowed_model_ids": [image_id]}).json()["data"]["key"]

    picture = "data:image/png;base64,aGk="
    with data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
        client = sdk(gateway, key)
        # Ark's models are given images too, in the generation request, so they have the one endpoint.
        assert {model.id: model.to_dict()["architecture"]["modality"] for model in client.models.list().data} == {seedream: "text+image->image"}

        # Ark's own fields ride beside OpenAI's, as its SDK and LiteLLM send them; nothing is renamed or dropped.
        fields = {"watermark": False, "seed": 7, "optimize_prompt_options": {"mode": "standard"}, "safety_identifier": "user-1", "output_format": "png", "background": "opaque"}
        made = client.images.generate(model=seedream, prompt="a red kite", size="1K", response_format="b64_json", extra_body=fields)  # type: ignore[call-overload]
        assert (made.data[0].b64_json, made.to_dict()["data"][0]["size"], made.to_dict()["usage"]["generated_images"]) == ("aGk=", "1024x1024", 1)
        assert requests[-1] == {
            "url": "https://ark.cn-beijing.volces.com/api/v3/images/generations",
            "authorization": "Bearer ark-secret",
            "body": {"model": seedream, "prompt": "a red kite", "size": "1K", "response_format": "b64_json", **fields},
        }

        # An edit is the same request with images in it.
        client.images.generate(model=seedream, prompt="put the logo on it", size="2K", extra_body={"image": [picture, picture]})  # type: ignore[call-overload]
        assert requests[-1]["url"].endswith("/api/v3/images/generations") and requests[-1]["body"]["image"] == [picture, picture]

        layers = client.images.generate(model=seedream, prompt="", extra_body={"image": picture, "layer_decomposition": True, "layer_decomposition_options": {"max_images": 5}})  # type: ignore[call-overload]
        assert [(item["z_index"], item["size"]) for item in layers.to_dict()["data"]] == [(0, "2048x2048"), (1, "612x408")]
        assert requests[-1]["body"]["layer_decomposition_options"] == {"max_images": 5}

        # Ark has no edits endpoint, and a form is not turned into its JSON.
        forwarded = len(requests)
        with pytest.raises(openai.BadRequestError) as no_endpoint:
            client.images.edit(model=seedream, image=("logo.png", b"\x89PNG", "image/png"), prompt="put the logo on it")
        assert no_endpoint.value.code == "model_endpoint_mismatch" and "/v1/images/generations" in str(no_endpoint.value)
        assert len(requests) == forwarded

    small, large, given = Decimal("0.018571429"), Decimal("0.032857143"), Decimal("0.007142857")
    rows = [row for row in logs(owned_engine) if row.tenant_id == owner]
    # Ark reports no input tokens; a call costs what its images cost, each by its own pixels.
    assert [(row.endpoint, row.status_code, row.upstream_model_id, row.prompt_tokens, row.completion_tokens, row.total_tokens, row.usage_source, row.cost, row.usage_details) for row in rows] == [
        ("images.generations", 200, image_id, None, 4096, 4096, "reported", small, {"generated_images": 1, "image_sizes": ["1024x1024"]}),
        ("images.generations", 200, image_id, None, 4096, 4096, "reported", large + 2 * given, {"generated_images": 1, "input_images": 2, "image_sizes": ["2048x2048"]}),
        ("images.generations", 200, image_id, None, 17360, 17360, "reported", large + small + given, {"generated_images": 2, "input_images": 1, "image_sizes": ["2048x2048", "612x408"]}),
        ("images.edits", 400, None, None, None, None, "unavailable", None, {"input_images": 1}),
    ]


def test_an_anthropic_protocol_model_is_relayed_natively_on_messages(owned_engine: Engine) -> None:
    owner = uuid.uuid4().hex
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        # Registered with the /v1 of the OpenAI habit, which the driver and the gateway both take off.
        native_id = register_model(db, owner, "Anthropic", "claude-native", "chat", "https://anthropic.internal/v1", "anthropic-secret")
        db.commit()
    upstream = _Upstream()
    system = [{"type": "text", "text": "long instructions", "cache_control": {"type": "ephemeral"}}]
    question = [{"role": "user", "content": "hello"}]

    with management(owned_engine, owner) as admin:
        (model,) = admin.get(f"{_PREFIX}/catalog").json()["data"]["models"]
        assert (model["model_id"], model["protocol"], model["servable_types"], model["state"]) == (native_id, "anthropic", ["chat"], "callable")
        key = admin.post(f"{_PREFIX}/keys", json={"name": "claude", "allowed_model_ids": [native_id]}).json()["data"]["key"]

    with data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
        client = anthropic_sdk(gateway, key)
        message = client.messages.create(model="claude-native", max_tokens=32, system=system, messages=question)  # type: ignore[arg-type]
        assert (message.content[0].text, message.usage.input_tokens, message.usage.cache_read_input_tokens, message.usage.output_tokens) == ("hi", 4, 30, 2)
        # The request arrives as the SDK built it: cache control intact, the upstream's own credential and no bearer token.
        assert upstream.requests[-1] == {
            "url": "https://anthropic.internal/v1/messages",
            "authorization": None,
            "body": {"model": "claude-native", "max_tokens": 32, "system": system, "messages": question},
        }
        assert (upstream.headers[-1]["x-api-key"], upstream.headers[-1]["anthropic-version"]) == ("anthropic-secret", "2023-06-01")

        with client.messages.stream(model="claude-native", max_tokens=32, messages=question) as stream:  # type: ignore[arg-type]
            assert "".join(stream.text_stream) == "hi"
            final = stream.get_final_message()
        assert (final.usage.output_tokens, final.usage.cache_read_input_tokens) == (2, 30)
        assert "stream_options" not in upstream.requests[-1]["body"]

        forwarded = len(upstream.requests)
        with pytest.raises(openai.BadRequestError) as mismatch:
            sdk(gateway, key).chat.completions.create(model="claude-native", messages=question)  # type: ignore[arg-type]
        assert mismatch.value.code == "model_endpoint_mismatch"
        assert len(upstream.requests) == forwarded

    rows = [row for row in logs(owned_engine) if row.tenant_id == owner]
    assert [(row.endpoint, row.stream, row.status_code, row.prompt_tokens, row.completion_tokens, row.total_tokens, row.cache_read_input_tokens, row.usage_source) for row in rows] == [
        ("messages", False, 200, 34, 2, 36, 30, "reported"),
        ("messages", True, 200, 34, 2, 36, 30, "reported"),
        ("chat.completions", False, 400, None, None, None, None, "unavailable"),
    ]


def test_responses_requests_are_relayed_to_models_whose_service_has_the_api_and_bridged_to_the_others(owned_engine: Engine) -> None:
    owner = uuid.uuid4().hex
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        # DashScope has the Responses API for its qwen3.5 family; DeepSeek's service is not known to have one.
        serving_id = register_model(db, owner, "Tongyi-Qianwen", "qwen3.5-flash", "chat", "", "dashscope-secret")
        plain_id = register_model(db, owner, "DeepSeek", "deepseek-plain", "chat", "", "deepseek-secret")
        db.commit()
    upstream = _Upstream()
    picture = {"type": "input_image", "image_url": "data:image/png;base64,iVBORw0KGgo="}
    question = [{"role": "user", "content": [{"type": "input_text", "text": "what is this?"}, picture]}]

    with management(owned_engine, owner) as admin:
        models = {item["model_id"]: item for item in admin.get(f"{_PREFIX}/catalog").json()["data"]["models"]}
        assert models[serving_id]["endpoints"] == models[plain_id]["endpoints"] == ["chat.completions", "messages", "responses"]
        key = admin.post(f"{_PREFIX}/keys", json={"name": "agents", "allowed_model_ids": [serving_id, plain_id]}).json()["data"]["key"]

    with data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
        client = sdk(gateway, key)
        answer = client.responses.create(model="qwen3.5-flash", instructions="be brief", input=question, user="job-9")  # type: ignore[arg-type]
        assert (answer.output_text, answer.usage.total_tokens if answer.usage else None) == ("hi", 11)
        assert upstream.requests[-1] == {
            "url": "https://dashscope.aliyuncs.com/compatible-mode/v1/responses",
            "authorization": "Bearer dashscope-secret",
            "body": {"model": "qwen3.5-flash", "instructions": "be brief", "input": question, "user": "job-9"},
        }

        events = list(client.responses.create(model="qwen3.5-flash", input="hello", stream=True))
        assert [event.type for event in events] == ["response.created", "response.output_text.delta", "response.completed"]
        assert events[-1].response.usage.input_tokens_details.cached_tokens == 4  # type: ignore[union-attr]
        assert "stream_options" not in upstream.requests[-1]["body"]

        # The other model is asked over chat completions, and the real SDK reads what the gateway makes of its answer.
        bridged = client.responses.create(model="deepseek-plain", instructions="be brief", input="hello")
        assert (bridged.output_text, bridged.status, bridged.model, bridged.usage.total_tokens if bridged.usage else None) == ("hi", "completed", "deepseek-plain", 5)
        assert upstream.requests[-1] == {
            "url": "https://api.deepseek.com/v1/chat/completions",
            "authorization": "Bearer deepseek-secret",
            "body": {"model": "deepseek-plain", "messages": [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hello"}]},
        }

        events = list(client.responses.create(model="deepseek-plain", input="hello", stream=True))
        kinds = [event.type for event in events]
        assert (kinds[0], kinds[-1]) == ("response.created", "response.completed") and "response.output_text.delta" in kinds
        assert (events[-1].response.output_text, events[-1].response.usage.total_tokens) == ("hi", 5)  # type: ignore[union-attr]
        assert upstream.requests[-1]["body"]["stream_options"] == {"include_usage": True}

    rows = [row for row in logs(owned_engine) if row.tenant_id == owner]
    assert [(row.endpoint, row.stream, row.status_code, row.prompt_tokens, row.completion_tokens, row.total_tokens, row.cache_read_input_tokens, row.end_user) for row in rows] == [
        ("responses", False, 200, 9, 2, 11, 4, "job-9"),
        ("responses", True, 200, 9, 2, 11, 4, None),
        ("responses", False, 200, 3, 2, 5, None, None),
        ("responses", True, 200, 3, 2, 5, None, None),
    ]


def test_web_key_import(owned_engine: Engine) -> None:
    from api.db.db_models import User

    owner = uuid.uuid4().hex
    token = "sk-" + uuid.uuid4().hex
    entry = {"tenant_id": owner, "source_id": "1", "sha256": hash_key(token), "name": "team", "description": "Team integration", "status": "active", "expires_at": None, "unresolved": []}
    batch = {"source": owner, "keys": [entry]}
    route = f"{_PREFIX}/keys/import"
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        db.add(User(id=owner, nickname="operator", email=f"{owner}@example.test", is_superuser=False))
        db.commit()
    with management(owned_engine, owner) as client:
        assert client.post(f"{route}/preview", json=batch).status_code == 403
        with Session(owned_engine) as db:
            db.execute(sa.update(User).where(User.id == owner).values(is_superuser=True))
            db.commit()
        invalid = client.post(f"{route}/preview", json={"source": owner, "keys": [{**entry, "key": token}]})
        assert invalid.status_code == 422 and token not in invalid.text and "row 1" in invalid.text
        assert client.post(f"{route}/apply", json={"source": owner, "keys": [{**entry, "tenant_id": "other"}]}).status_code == 403
        assert client.post(f"{route}/preview", content=b"x" * (2 * 1024 * 1024 + 1)).status_code == 413
        preview = client.post(f"{route}/preview", json=batch)
        assert preview.headers["Cache-Control"] == "no-store" and preview.json()["data"]["results"][0]["action"] == "would_import"
        assert entry["sha256"] not in preview.text
        conflicting = client.post(f"{route}/apply", json={"source": owner, "keys": [entry, entry]})
        assert conflicting.json()["data"]["applied"] is False
        assert client.get(f"{_PREFIX}/keys").json()["data"] == []
        applied = client.post(f"{route}/apply", json=batch).json()["data"]
        assert applied["applied"] and applied["results"][0]["action"] == "imported"
        assert client.post(f"{route}/apply", json=batch).json()["data"]["results"][0]["action"] == "already_imported"
        with Session(owned_engine) as db:
            key = db.get(GatewayKey, applied["results"][0]["key_id"])
            assert key and (key.created_by, key.description) == (owner, "Team integration")
    with data_plane(owned_engine, httpx.MockTransport(_Upstream())) as gateway:
        assert gateway.get("/v1/models", headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_imported_keys_use_the_existing_gateway_lifecycle(owned_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from api.db import db_models
    from api.model_gateway.import_keys import main

    owner = uuid.uuid4().hex
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        native = {
            factory: register_model(db, owner, factory, f"direct-{i}", "chat", f"https://native-{i}.test/v1", f"native-{i}") for i, factory in enumerate(("OpenAI", "ZHIPU-AI", "Tongyi-Qianwen"))
        }
        bridge = register_model(db, owner, "OpenAI-API-Compatible", "bridged-chat", "chat", "https://compat.test/v1", "bridge-test")
        register_model(db, owner, "VLLM", "private-chat", "chat", "http://models.internal:8000", "upstream-test")
        db.commit()
    # The real operator CLI gets only a scratch DB. NullPool avoids sharing connections between its event loops.
    engine = create_async_engine(owned_engine.url, poolclass=sa.pool.NullPool)
    monkeypatch.setattr(db_models, "async_session_factory", async_sessionmaker(engine, expire_on_commit=False))
    path = tmp_path / "manifest.json"
    tokens = ["sk-" + uuid.uuid4().hex for _ in range(3)]
    keys = [
        {
            "tenant_id": owner,
            "source_id": str(i),
            "sha256": hash_key(token),
            "name": f"job{i}",
            "status": "active",
            "allowed_model_ids": [*native.values(), bridge],
            "expires_at": None,
            "unresolved": [],
        }
        for i, token in enumerate(tokens)
    ]
    keys[1]["status"] = "disabled"
    keys[2]["expires_at"] = "2000-01-01T00:00:00Z"
    bare = tokens[0].removeprefix("sk-")
    keys[0].update(alternate_sha256=[hash_key(bare)], allow_raw_authorization=True)

    def run(rows: list[dict[str, Any]], *, apply: bool, expected: int = 0) -> list[dict[str, Any]]:
        path.write_text(json.dumps({"source": "test-cluster", "keys": rows}), encoding="utf-8")
        monkeypatch.setattr(sys, "argv", ["import_keys", str(path), *(["--apply"] if apply else [])])
        assert main() == expected
        output = capsys.readouterr().out
        assert all(token not in output and hash_key(token) not in output for token in [*tokens, bare])
        return json.loads(output.splitlines()[-1])["results"]

    assert run(keys, apply=False)[0]["action"] == "would_import"
    assert run([*keys, {**keys[0], "unresolved": ["owner balance"]}], apply=True, expected=1)[-1]["error"] == "unresolved_source_policy"
    with Session(owned_engine) as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(GatewayKey)) == 0
    imported = run(keys, apply=True)
    key_id = imported[0]["key_id"]
    assert all(row["action"] == "already_imported" for row in run(keys, apply=True))
    assert run([{**keys[0], "allowed_model_ids": [], "allow_all_models": True}], apply=True, expected=1)[0]["error"] == "source_record_changed"
    assert run([{**keys[0], "source_id": "different"}], apply=True, expected=1)[0]["error"] == "credential_already_registered"
    fresh = {**keys[0], "source_id": "extra", "sha256": hash_key("sk-" + uuid.uuid4().hex), "alternate_sha256": []}
    assert run([fresh], apply=True, expected=1)[0]["error"] == "name_in_use"
    assert run([{**fresh, "tenant_id": "missing"}], apply=True, expected=1)[0]["error"] == "unknown_tenant"
    assert "allowed_model_ids" in run([{**fresh, "name": "extra", "allowed_model_ids": [uuid.uuid4().hex]}], apply=True, expected=1)[0]["error"]

    upstream = _Upstream()
    with management(owned_engine, owner) as admin, data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
        original = sdk(gateway, tokens[0])
        assert {entry.id for entry in original.models.list().data} == {"bridged-chat", "direct-0", "direct-1", "direct-2"}
        assert gateway.get("/v1/models", headers={"Authorization": bare}).status_code == 200
        assert sdk(gateway, bare).models.list().data
        assert gateway.get("/v1/models", headers={"Authorization": tokens[1]}).json()["error"]["code"] == "invalid_api_key"
        messages = [{"role": "user", "content": "hello"}]
        for i in range(len(native)):
            assert original.chat.completions.create(model=f"direct-{i}", messages=messages).choices[0].message.content == "hi"
            assert (upstream.requests[-1]["url"], upstream.requests[-1]["authorization"]) == (f"https://native-{i}.test/v1/chat/completions", f"Bearer native-{i}")
        with original.chat.completions.create(model="bridged-chat", messages=messages, stream=True) as stream:
            assert next(stream).choices[0].delta.content == "hi"
            list(stream)
        assert (upstream.requests[-1]["url"], upstream.requests[-1]["authorization"]) == ("https://compat.test/v1/chat/completions", "Bearer bridge-test")
        with pytest.raises(openai.PermissionDeniedError):
            original.chat.completions.create(model="private-chat", messages=messages)
        for token, code in ((tokens[1], "api_key_disabled"), (tokens[2], "api_key_expired"), (hash_key(tokens[0]), "invalid_api_key")):
            with pytest.raises(openai.AuthenticationError) as refused:
                sdk(gateway, token).models.list()
            assert refused.value.code == code
        url = f"{_PREFIX}/keys/{key_id}"
        admin.patch(url, json={"status": "disabled"}).raise_for_status()
        assert run(keys, apply=True)[0]["current_status"] == "disabled"
        with pytest.raises(openai.AuthenticationError) as disabled:
            original.models.list()
        assert disabled.value.code == "api_key_disabled"
        assert gateway.get("/v1/models", headers={"Authorization": bare}).status_code == 401
        assert len(upstream.requests) == 4
        admin.patch(url, json={"status": "active"}).raise_for_status()
        rotated = admin.post(f"{url}/rotate", json={"grace_period_seconds": 600}).json()["data"]
        assert original.models.list().data and sdk(gateway, rotated["key"]).models.list().data
        assert gateway.get("/v1/models", headers={"Authorization": bare}).status_code == 200
        assert gateway.get("/v1/models", headers={"Authorization": rotated["key"]}).status_code == 401
        admin.post(f"{url}/rotate", json={"grace_period_seconds": 0}).raise_for_status()
        with pytest.raises(openai.AuthenticationError):
            original.models.list()
        assert gateway.get("/v1/models", headers={"Authorization": bare}).status_code == 401
        admin.post(f"{url}/revoke").raise_for_status()
        assert run(keys, apply=True)[0]["current_status"] == "revoked"
        with pytest.raises(openai.AuthenticationError):
            original.models.list()
    with Session(owned_engine) as db:
        assert db.scalar(sa.select(GatewayKey).where(GatewayKey.id == key_id)).status == "revoked"
        assert db.scalar(sa.select(GatewayRequestLog.key_id).where(GatewayRequestLog.status_code == 200)) == key_id


def test_concurrent_import_cannot_assign_one_spelling_to_two_tenants(owned_engine: Engine) -> None:
    from api.model_gateway.import_keys import import_keys
    from api.model_gateway.schemas import GatewayKeyImportBatch

    owners = [uuid.uuid4().hex for _ in range(2)]
    with Session(owned_engine) as db:
        db.add_all([tenant(owner) for owner in owners])
        db.commit()
    shared = hash_key(uuid.uuid4().hex)

    async def exercise() -> None:
        engine = create_async_engine(owned_engine.url)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        gate = asyncio.Barrier(2)

        async def submit(owner: str) -> bool:
            # A conflict on the second imported spelling must roll back both parent keys and all their spellings.
            entries = [
                {
                    "source_id": str(i),
                    "tenant_id": owner,
                    "sha256": hash_key(uuid.uuid4().hex),
                    "alternate_sha256": [shared] if i else [],
                    "name": str(i),
                    "status": "active",
                    "expires_at": None,
                    "unresolved": [],
                }
                for i in range(2)
            ]
            batch = GatewayKeyImportBatch.model_validate({"source": owner, "keys": entries})
            await gate.wait()
            try:
                async with sessions.begin() as session:
                    results = await import_keys(session, batch, apply=True)
                    return all(r.get("action") == "imported" for r in results)
            except IntegrityError:
                return False

        try:
            assert sorted(await asyncio.gather(*(submit(owner) for owner in owners))) == [False, True]
        finally:
            await engine.dispose()

    _run(exercise())
    with Session(owned_engine) as reader:
        assert reader.scalar(sa.select(sa.func.count()).select_from(GatewayKey)) == 2
        assert reader.scalar(sa.select(sa.func.count(sa.distinct(GatewayKey.tenant_id)))) == 1
        assert reader.scalar(sa.select(sa.func.count()).select_from(GatewayImportedCredential)) == 3


def _search_turn(request: httpx.Request) -> httpx.Response:
    """A model that searches once and then answers from what the search found."""
    body = json.loads(request.content)

    def chunk(delta: dict[str, Any], finish: str | None = None) -> bytes:
        return b"data: " + json.dumps({"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}).encode() + b"\n\n"

    def usage(prompt: int, completion: int) -> bytes:
        return b"data: " + json.dumps({"choices": [], "usage": {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}}).encode() + b"\n\n"

    if not any(message.get("role") == "tool" for message in body["messages"]):
        call = {"index": 0, "id": "call_1", "type": "function", "function": {"name": "web_search", "arguments": json.dumps({"query": "gateway conformance"})}}
        chunks = [chunk({"role": "assistant", "content": ""}), chunk({"tool_calls": [call]}), chunk({}, "tool_calls"), usage(40, 10), b"data: [DONE]\n\n"]
    else:
        chunks = [chunk({"role": "assistant", "content": ""}), chunk({"content": "A suite exists."}), chunk({}, "stop"), usage(90, 6), b"data: [DONE]\n\n"]
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_Chunks(chunks))


def test_a_models_web_search_is_run_at_the_search_service_its_owner_set_up(owned_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = uuid.uuid4().hex
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        chat_id = register_model(db, owner, "VLLM", "qwen-upstream", "chat", "http://models.internal:8000", "upstream-secret")
        db.commit()
    asked: list[tuple[SearchSettings, str]] = []

    async def found(settings: SearchSettings, query: str, tool: SearchTool) -> list[Hit]:
        asked.append((settings, query))
        return [Hit("Conformance suite", "https://example.org/suite", "The suite checks a gateway.", "2026-11-30")]

    # The owner's page tries a service out through the same search function the data plane uses.
    monkeypatch.setattr(web_search, "search", found)
    settings_url = f"{_PREFIX}/settings"
    with management(owned_engine, owner) as admin:
        assert admin.get(f"{_PREFIX}/catalog").json()["data"]["web_search"] is None
        # A service is saved complete or not at all.
        assert admin.patch(settings_url, json={"web_search": {"provider": "tavily"}}).status_code == 400
        assert admin.patch(settings_url, json={"web_search": {"provider": "searxng"}}).status_code == 400
        assert admin.patch(settings_url, json={"web_search": {"provider": "bing", "api_key": "k"}}).status_code == 422
        saved = admin.patch(settings_url, json={"web_search": {"provider": "tavily", "api_key": "tvly-secret", "max_results": 3}}).json()["data"]
        # The key is kept and never shown again.
        assert saved["web_search"] == {"provider": "tavily", "api_base": None, "max_results": 3, "has_api_key": True}
        assert "tvly-secret" not in admin.get(f"{_PREFIX}/catalog").text
        # Changing the service without its key keeps the key; changing other settings keeps the service.
        assert admin.patch(settings_url, json={"web_search": {"provider": "tavily", "max_results": 4}}).json()["data"]["web_search"]["has_api_key"] is True
        assert admin.patch(settings_url, json={"new_models_enabled": True}).json()["data"]["web_search"]["max_results"] == 4
        # Another service does not inherit it.
        assert admin.patch(settings_url, json={"web_search": {"provider": "brave"}}).status_code == 400
        # A trial searches with what the form holds, and with the key already stored for that service.
        trial = admin.post(f"{settings_url}/web-search/test", json={"provider": "tavily", "max_results": 4, "query": "gateway"}).json()["data"]
        assert (trial["ok"], trial["error_code"], [(hit["title"], hit["url"]) for hit in trial["results"]]) == (True, None, [("Conformance suite", "https://example.org/suite")])
        unsaved = admin.post(f"{settings_url}/web-search/test", json={"provider": "searxng", "api_base": "http://searx.internal:8080"}).json()["data"]
        assert unsaved["ok"] is True
        key = admin.post(f"{_PREFIX}/keys", json={"name": "searcher", "allowed_model_ids": [chat_id]}).json()["data"]
    stored = SearchSettings(provider="tavily", api_key="tvly-secret", max_results=4)
    assert asked == [(stored, "gateway"), (SearchSettings(provider="searxng", api_base="http://searx.internal:8080"), "model gateway")]
    with Session(owned_engine) as reader:
        row = reader.scalars(sa.select(GatewaySetting).where(GatewaySetting.tenant_id == owner)).one()
        assert row.web_search == {"provider": "tavily", "api_key": "tvly-secret", "api_base": "", "max_results": 4}

    asked.clear()
    tools: list[Any] = [{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}]
    prompt: list[Any] = [{"role": "user", "content": "Perform a web search for the query: gateway conformance"}]
    with data_plane(owned_engine, httpx.MockTransport(_search_turn), searcher=found) as gateway:
        message = anthropic_sdk(gateway, key["key"]).messages.create(model="qwen-upstream", max_tokens=256, messages=prompt, tools=tools)
    # Anthropic's own SDK reads the gateway's turn as it reads Anthropic's.
    assert [block.type for block in message.content] == ["server_tool_use", "web_search_tool_result", "text"]
    result = message.content[1]
    assert isinstance(result, anthropic.types.WebSearchToolResultBlock) and isinstance(result.content, list)
    assert [(item.title, item.url, item.page_age) for item in result.content] == [("Conformance suite", "https://example.org/suite", "2026-11-30")]
    assert message.usage.server_tool_use is not None and message.usage.server_tool_use.web_search_requests == 1
    assert (message.usage.input_tokens, message.usage.output_tokens, message.stop_reason) == (130, 16, "end_turn")
    assert asked == [(stored, "gateway conformance")]
    row = logs(owned_engine)[-1]
    # One search, and the gateway ran it: the details of a call say who did.
    searched = {"web_search_requests": 1, "web_search_by": "gateway"}
    assert (row.endpoint, row.status_code, row.prompt_tokens, row.completion_tokens, row.total_tokens, row.usage_details) == ("messages", 200, 130, 16, 146, searched)

    with management(owned_engine, owner) as admin:
        shown = admin.get(f"{_PREFIX}/logs").json()["data"]["items"][0]
        assert shown["usage_details"] == searched
        # Switched off, a model that asks for a search is told there is none.
        assert admin.patch(settings_url, json={"web_search": None}).json()["data"]["web_search"] is None
    asked.clear()
    with data_plane(owned_engine, httpx.MockTransport(_search_turn), searcher=found) as gateway:
        refused = anthropic_sdk(gateway, key["key"]).messages.create(model="qwen-upstream", max_tokens=256, messages=prompt, tools=tools)
    error = refused.content[1]
    assert isinstance(error, anthropic.types.WebSearchToolResultBlock) and isinstance(error.content, anthropic.types.WebSearchToolResultError)
    assert error.content.error_code == "unavailable" and asked == []


def test_a_five_hour_quota_opens_with_the_first_call_and_every_process_agrees_on_it(owned_engine: Engine) -> None:
    owner = uuid.uuid4().hex
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        chat_id = register_model(db, owner, "VLLM", "qwen-upstream", "chat", "http://models.internal:8000", "upstream-secret")
        db.commit()
    upstream = _Upstream()
    prompt = [{"role": "user", "content": "hello"}]
    quotas = [{"window": "5h", "unit": "tokens", "limit": 8}, {"window": "week", "unit": "tokens", "limit": 1000}]

    with management(owned_engine, owner) as admin:
        key = admin.post(f"{_PREFIX}/keys", json={"name": "five-hours", "quotas": quotas, "allowed_model_ids": [chat_id]}).json()["data"]
        # No call has opened the five-hour window yet: it has no end to tell.
        assert [(quota["window"], quota["used"], quota["resets_at"] is None) for quota in key["quotas"]] == [("5h", 0, True), ("week", 0, False)]

    # Each call uses 5 tokens. The limiter's clock stands a minute back, so every call is logged inside the window it opens.
    opened = (datetime.now(UTC) - timedelta(minutes=1)).replace(microsecond=0)
    resets = int((opened + timedelta(hours=5)).timestamp())
    with data_plane(owned_engine, httpx.MockTransport(upstream), clock=lambda: opened) as gateway:
        caller, authorization = sdk(gateway, key["key"]), {"authorization": f"Bearer {key['key']}"}
        as_codex = {**authorization, "user-agent": "codex_exec/0.172.0 (Windows 10.0.22631; x86_64) unknown"}
        first = gateway.post("/v1/chat/completions", headers=as_codex, json={"model": "qwen-upstream", "messages": prompt})
        caller.chat.completions.create(model="qwen-upstream", messages=prompt)
        with pytest.raises(openai.RateLimitError) as spent:
            caller.chat.completions.create(model="qwen-upstream", messages=prompt)
        usage = gateway.get("/v1/usage", headers=authorization).json()
    # Codex is told both windows in the headers it shows its user's limits from: nothing was used before its call.
    assert (first.status_code, first.headers["x-codex-primary-window-minutes"], first.headers["x-codex-primary-used-percent"], first.headers["x-codex-primary-reset-at"]) == (
        200,
        "300",
        "0.0",
        str(resets),
    )
    assert (first.headers["x-codex-secondary-window-minutes"], first.headers["x-codex-secondary-used-percent"]) == ("10080", "0.0")
    # The refusal names the end of the window, as a time for Codex and in words for whoever reads the message.
    assert (spent.value.code, spent.value.type, spent.value.body["resets_at"]) == ("insufficient_quota", "usage_limit_reached", resets)
    assert "every 5 hours" in spent.value.message and "The quota starts over in 5 h, at " in spent.value.message
    assert [(quota["window"], quota["used"], quota["remaining"]) for quota in usage["quotas"]] == [("5h", 10, 0), ("week", 10, 990)]
    assert usage["quotas"][0]["resets_at"] == (opened + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")

    with Session(owned_engine) as reader:
        stored = reader.get(GatewayKey, key["id"])
        assert stored is not None and stored.quota_windows == {"5h": opened.isoformat()}

    # Another process, with the real clock: it finds the window on the key's row and what was used in it in the logs.
    with data_plane(owned_engine, httpx.MockTransport(upstream)) as restarted:
        with pytest.raises(openai.RateLimitError) as still_spent:
            sdk(restarted, key["key"]).chat.completions.create(model="qwen-upstream", messages=prompt)
        assert still_spent.value.body["resets_at"] == resets
    assert len(upstream.requests) == 2

    with management(owned_engine, owner) as admin:
        shown = admin.get(f"{_PREFIX}/keys").json()["data"][0]["quotas"]
        assert [(quota["window"], quota["used"], quota["remaining"]) for quota in shown] == [("5h", 10, 0), ("week", 10, 990)]
        assert shown[0]["resets_at"] == (opened + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        # Taking the five-hour quota away forgets its window with it.
        weekly = admin.patch(f"{_PREFIX}/keys/{key['id']}", json={"quotas": [{"window": "week", "limit": 1000}]}).json()["data"]
        assert [quota["window"] for quota in weekly["quotas"]] == ["week"]
    with Session(owned_engine) as reader:
        stored = reader.get(GatewayKey, key["id"])
        assert stored is not None and (stored.quotas, stored.quota_windows) == ([{"window": "week", "unit": "tokens", "limit": 1000}], {})


def test_the_call_that_opens_a_five_hour_window_is_counted_in_it_when_the_logs_are_read_back(owned_engine: Engine) -> None:
    """With the real clock, as in service: a call arrives a moment before the window it opens."""
    owner = uuid.uuid4().hex
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        chat_id = register_model(db, owner, "VLLM", "qwen-upstream", "chat", "http://models.internal:8000", "upstream-secret")
        db.commit()
    upstream = _Upstream()
    prompt = [{"role": "user", "content": "hello"}]
    with management(owned_engine, owner) as admin:
        key = admin.post(f"{_PREFIX}/keys", json={"name": "five-hours", "quotas": [{"window": "5h", "limit": 8}], "allowed_model_ids": [chat_id]}).json()["data"]
    authorization = {"authorization": f"Bearer {key['key']}"}

    # Each call uses 5 tokens: the second crosses the quota of 8 and the third is refused.
    with data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
        caller = sdk(gateway, key["key"])
        caller.chat.completions.create(model="qwen-upstream", messages=prompt)
        assert [(quota["window"], quota["used"]) for quota in gateway.get("/v1/usage", headers=authorization).json()["quotas"]] == [("5h", 5)]
        caller.chat.completions.create(model="qwen-upstream", messages=prompt)
        with pytest.raises(openai.RateLimitError):
            caller.chat.completions.create(model="qwen-upstream", messages=prompt)

    # A new process has only the logs to go by, and finds both calls in the window: it is still spent.
    with data_plane(owned_engine, httpx.MockTransport(upstream)) as restarted:
        with pytest.raises(openai.RateLimitError):
            sdk(restarted, key["key"]).chat.completions.create(model="qwen-upstream", messages=prompt)
        assert [(quota["used"], quota["remaining"]) for quota in restarted.get("/v1/usage", headers=authorization).json()["quotas"]] == [(10, 0)]
    assert len(upstream.requests) == 2
    with management(owned_engine, owner) as admin:
        assert [(quota["window"], quota["used"]) for quota in admin.get(f"{_PREFIX}/keys").json()["data"][0]["quotas"]] == [("5h", 10)]


def test_image_budget_only_counts_images_and_survives_log_pruning(owned_engine: Engine) -> None:
    owner = uuid.uuid4().hex
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        chat = register_model(db, owner, "OpenAI", "gpt-5.4", "chat", "", "openai-secret")
        image = register_model(db, owner, "OpenAI", "gpt-image-2", "image_generation", "", "openai-secret")
        db.commit()
    # One requested image costs less than this budget. Two exceed it, even if one came from a Responses tool.
    price = default_table().lookup("OpenAI", "gpt-image-2")
    assert price and price.base.output_image
    image_cost = price.base.output_image * 1000
    budget = {"window": "day", "unit": "image_usd", "limit": float(image_cost * Decimal("1.5"))}
    with management(owned_engine, owner) as admin:
        admin.patch(f"{_PREFIX}/catalog/models/{chat}", json={"input_cost_per_token": "0.1", "output_cost_per_token": "0.2"})
        key = admin.post(f"{_PREFIX}/keys", json={"name": "gallery", "allowed_model_ids": [chat, image], "ipm_limit": 4, "quotas": [budget]}).json()["data"]
        assert key["ipm_limit"] == 4 and key["quotas"][0]["used"] == 0
    authorization = {"authorization": f"Bearer {key['key']}"}
    calls: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        image_usage = {"input_tokens": 0, "input_tokens_details": {"image_tokens": 0}, "output_tokens": 1000, "total_tokens": 1000}
        if request.url.path.endswith("/images/generations"):
            return httpx.Response(200, json={"data": [{"b64_json": "aGk="}], "usage": image_usage})
        answer = _response_object("gpt-5.4")
        if json.loads(request.content).get("tools"):
            answer.update(output=[{"type": "image_generation_call", "id": "ig1", "result": "aGk=", "status": "completed"}], tool_usage={"image_gen": image_usage})
        return httpx.Response(200, json=answer)

    text_request = {"model": "gpt-5.4", "input": "Hi"}
    hosted = {**text_request, "tools": [{"type": "image_generation", "model": "gpt-image-2"}], "max_tool_calls": 1}
    direct = {"model": "gpt-image-2", "prompt": "a square"}
    with data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
        assert gateway.post("/v1/responses", headers=authorization, json=hosted).status_code == 200
        usage = gateway.get("/v1/usage", headers=authorization).json()
        assert usage["limits"]["ipm"] == 4 and usage["quotas"][0]["used"] == float(image_cost)
        assert usage["today"]["cost"] > budget["limit"]
        assert gateway.post("/v1/images/generations", headers=authorization, json=direct).status_code == 200
        assert gateway.post("/v1/responses", headers=authorization, json=hosted).status_code == 429
        assert gateway.post("/v1/responses", headers=authorization, json=text_request).status_code == 200
    with Session(owned_engine) as reader:
        assert reader.scalar(sa.select(sa.func.sum(GatewayDailyUsage.image_spend)).where(GatewayDailyUsage.key_id == key["id"])) == image_cost * 2
        reader.execute(sa.delete(GatewayRequestLog).where(GatewayRequestLog.key_id == key["id"]))
        reader.commit()
    with data_plane(owned_engine, httpx.MockTransport(upstream)) as restarted:
        refused = restarted.post("/v1/images/generations", headers=authorization, json=direct)
        assert refused.status_code == 429 and refused.json()["error"]["code"] == "insufficient_quota"
        assert len(calls) == 3
    with management(owned_engine, owner) as admin:
        shown = admin.get(f"{_PREFIX}/keys").json()["data"][0]
        assert shown["quotas"][0]["used"] == float(image_cost * 2) and shown["quotas"][0]["remaining"] == 0
        cleared = admin.patch(f"{_PREFIX}/keys/{key['id']}", json={"ipm_limit": None, "quotas": []}).json()["data"]
        assert cleared["ipm_limit"] is None and cleared["quotas"] == []


async def test_budget_upgrade_keeps_pruned_spend_and_rounds_retained_receipts(owned_engine: Engine) -> None:
    stamp = datetime(2026, 12, 1, 23, 59, tzinfo=UTC)
    cfg = _alembic_config()
    with owned_engine.begin() as connection:
        cfg.attributes["connection"] = connection
        # Keep the round trip local to the budget migration as new revisions land.
        command.stamp(cfg, "fa7298cbe416", purge=True)
        command.downgrade(cfg, "e51217aa64bf")
        metadata = sa.MetaData(schema="usr_ai")
        history = sa.Table(GatewayRequestLog.__tablename__, metadata, autoload_with=connection)
        daily = sa.Table(GatewayDailyUsage.__tablename__, metadata, autoload_with=connection)
        assert "budget_nano_usd" not in history.c and "budget_nano_usd" not in daily.c
        for name, retained, total in (("complete", 2, "0.0009999990"), ("partial", 2, "0.0019999994"), ("pruned", 0, "0.0123456785")):
            bucket = {"tenant_id": "t", "key_id": name, "key_name": name, "endpoint": "embeddings"}
            connection.execute(daily.insert().values(**bucket, id=name, date=stamp.date(), spend=Decimal(total)))
            for i in range(retained):
                connection.execute(history.insert().values(**bucket, id=f"{name}-{i}", started_at=stamp, status_code=200, duration_ms=2, cost=Decimal("0.0004999995")))
    with owned_engine.begin() as connection:
        cfg.attributes["connection"] = connection
        command.upgrade(cfg, "fa7298cbe416")
    with Session(owned_engine) as reader:
        assert {row.id: (row.spend, row.budget_nano_usd) for row in reader.scalars(sa.select(GatewayDailyUsage))} == {
            "complete": (Decimal("0.0009999990"), 1_000_000),
            "partial": (Decimal("0.0019999994"), 2_000_000),
            "pruned": (Decimal("0.0123456785"), 12_345_679),
        }
    engine = create_async_engine(owned_engine.url)
    store = SqlGatewayStore(async_sessionmaker(engine, expire_on_commit=False))
    try:
        assert await store.quota_used_since("complete", "usd", stamp) == 1_000_000
        # The original price rounds down. The ten-place reporting column rounds it up to a tie.
        await store.record(RequestLogEntry("new", "t", "complete", "complete", "embeddings", stamp, status_code=200, reported_cost=Decimal("0.000000001499")))
        midnight = stamp.replace(hour=0, minute=0)
        assert await store.quota_used_since("complete", "usd", stamp) == 1_000_001
        assert await store.quota_used_since("complete", "usd", midnight) == 1_000_001
        with Session(owned_engine) as reader:
            receipt = reader.get(GatewayRequestLog, "new")
            assert receipt is not None and (receipt.cost, receipt.budget_nano_usd) == (Decimal("0.0000000015"), 1)
        assert await store.delete_logs_before(stamp + timedelta(minutes=1), 10) == 5
        assert await store.quota_used_since("complete", "usd", midnight) == 1_000_001
    finally:
        await engine.dispose()


def test_management_and_caller_show_rounded_budgets_without_changing_reported_cost(owned_engine: Engine) -> None:
    owner = uuid.uuid4().hex
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        model_id = register_model(db, owner, "Xinference", "bge-upstream", "embedding", "http://models.internal:9997/v1", "x")
        db.commit()
    budgets = [{"window": window, "unit": "usd", "limit": 1} for window in ("5h", "day", "week", "month")]
    with management(owned_engine, owner) as admin:
        # Four tokens per call. Two charges of 749.5 nanodollars round individually to 1500 in total.
        response = admin.patch(f"{_PREFIX}/catalog/models/{model_id}", json={"input_cost_per_token": "0.000000187375"})
        assert response.status_code == 200, response.text
        issued = admin.post(f"{_PREFIX}/keys", json={"name": "metered", "quotas": budgets, "allowed_model_ids": [model_id]}).json()["data"]
    with data_plane(owned_engine, httpx.MockTransport(_Upstream())) as gateway:
        caller = sdk(gateway, issued["key"])
        for _ in range(2):
            caller.embeddings.create(model="bge-upstream", input="test")
        usage = gateway.get("/v1/usage", headers={"Authorization": f"Bearer {issued['key']}"}).json()
        assert usage["today"]["cost"] == 0.000001499
        assert [(q["window"], q["used"]) for q in usage["quotas"]] == [(q["window"], 0.000002) for q in budgets]
    with management(owned_engine, owner) as admin:
        assert admin.get(f"{_PREFIX}/keys").json()["data"][0]["quotas"] == usage["quotas"]


def test_a_budget_is_spent_by_what_the_calls_cost_and_every_process_reads_the_same_spend(owned_engine: Engine) -> None:
    owner = uuid.uuid4().hex
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        chat_id = register_model(db, owner, "VLLM", "qwen-upstream", "chat", "http://models.internal:8000", "upstream-secret")
        free_id = register_model(db, owner, "VLLM", "free-upstream", "chat", "http://models.internal:8000", "upstream-secret")
        db.commit()
    upstream = _Upstream()
    prompt = [{"role": "user", "content": "hello"}]
    # A budget for the day, read back from the daily sums, and one for five hours, read back from the logs.
    budgets = [{"window": "5h", "unit": "usd", "limit": 0.01}, {"window": "day", "unit": "tokens", "limit": 1000}, {"window": "day", "unit": "usd", "limit": 0.01}]

    with management(owned_engine, owner) as admin:
        # Three prompt tokens at $0.001 and two completion tokens at $0.002: $0.007 a call. The other model has no price.
        admin.patch(f"{_PREFIX}/catalog/models/{chat_id}", json={"input_cost_per_token": "0.001", "output_cost_per_token": "0.002"})
        key = admin.post(f"{_PREFIX}/keys", json={"name": "budgeted", "quotas": budgets, "allowed_model_ids": [chat_id, free_id]}).json()["data"]
        assert [(quota["window"], quota["unit"], quota["limit"], quota["used"]) for quota in key["quotas"]] == [("5h", "usd", 0.01, 0.0), ("day", "tokens", 1000, 0), ("day", "usd", 0.01, 0.0)]
    with Session(owned_engine) as reader:
        stored = reader.get(GatewayKey, key["id"])
        assert stored is not None and stored.quotas == budgets
    authorization = {"authorization": f"Bearer {key['key']}"}

    def standing(client: Any) -> list[tuple[str, str, Any, Any]]:
        return [(quota["window"], quota["unit"], quota["used"], quota["remaining"]) for quota in client.get("/v1/usage", headers=authorization).json()["quotas"]]

    with data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
        caller = sdk(gateway, key["key"])
        # A call of the model nobody priced uses tokens and costs nothing.
        caller.chat.completions.create(model="free-upstream", messages=prompt)
        caller.chat.completions.create(model="qwen-upstream", messages=prompt)
        assert standing(gateway) == [("5h", "usd", 0.007, 0.003), ("day", "tokens", 10, 990), ("day", "usd", 0.007, 0.003)]
        # $0.007 of $0.01: this call crosses both budgets and completes, the next one is refused.
        caller.chat.completions.create(model="qwen-upstream", messages=prompt)
        with pytest.raises(openai.RateLimitError) as spent:
            caller.chat.completions.create(model="qwen-upstream", messages=prompt)
        assert (spent.value.code, spent.value.type) == ("insufficient_quota", "usage_limit_reached")
        assert "its quota of $0.01 every 5 hours" in spent.value.message
        assert len(upstream.requests) == 3

    # A new process has the daily sums and the logs to go by: both budgets are still spent.
    with data_plane(owned_engine, httpx.MockTransport(upstream)) as restarted:
        with pytest.raises(openai.RateLimitError):
            sdk(restarted, key["key"]).chat.completions.create(model="free-upstream", messages=prompt)
        assert standing(restarted) == [("5h", "usd", 0.014, 0.0), ("day", "tokens", 15, 985), ("day", "usd", 0.014, 0.0)]
    assert len(upstream.requests) == 3

    with management(owned_engine, owner) as admin:
        shown = admin.get(f"{_PREFIX}/keys").json()["data"][0]["quotas"]
        assert [(quota["window"], quota["unit"], quota["used"], quota["remaining"]) for quota in shown] == [("5h", "usd", 0.014, 0.0), ("day", "tokens", 15, 985), ("day", "usd", 0.014, 0.0)]
        # Taking the day's budget away leaves its token quota, and the five-hour window stays open for the budget it still has.
        fewer = admin.patch(f"{_PREFIX}/keys/{key['id']}", json={"quotas": budgets[:2]}).json()["data"]
        assert [(quota["window"], quota["unit"]) for quota in fewer["quotas"]] == [("5h", "usd"), ("day", "tokens")]
    with Session(owned_engine) as reader:
        stored = reader.get(GatewayKey, key["id"])
        assert stored is not None and stored.quotas == budgets[:2] and list(stored.quota_windows) == ["5h"]


def test_gateway_limits_refuse_and_quota_survives_a_restart(owned_engine: Engine) -> None:
    owner = uuid.uuid4().hex
    with Session(owned_engine) as db:
        db.add(tenant(owner))
        chat_id = register_model(db, owner, "VLLM", "qwen-upstream", "chat", "http://models.internal:8000", "upstream-secret")
        db.commit()
    upstream = _Upstream()
    prompt = [{"role": "user", "content": "hello"}]

    with management(owned_engine, owner) as admin:
        chat_model = admin.patch(f"{_PREFIX}/catalog/models/{chat_id}", json={"max_parallel_requests": 8}).json()["data"]
        assert chat_model["max_parallel_requests"] == 8 and chat_model["rpm_limit"] is None
        scope = {"allowed_model_ids": [chat_id]}
        rate_key = admin.post(f"{_PREFIX}/keys", json={"name": "rate-limited", "rpm_limit": 2, **scope}).json()["data"]
        token_key = admin.post(f"{_PREFIX}/keys", json={"name": "token-limited", "tpm_limit": 4, **scope}).json()["data"]
        quota_key = admin.post(f"{_PREFIX}/keys", json={"name": "quota-limited", "quotas": [{"window": "day", "limit": 8}], **scope}).json()["data"]
        tomorrow = (datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert (rate_key["rpm_limit"], token_key["tpm_limit"], rate_key["quotas"]) == (2, 4, [])
        assert quota_key["quotas"] == [{"window": "day", "unit": "tokens", "limit": 8, "used": 0, "remaining": 8, "resets_at": tomorrow}]
        assert admin.post(f"{_PREFIX}/keys", json={"name": "half-quota", "quotas": [{"window": "day"}]}).status_code == 422
    with Session(owned_engine) as reader:
        stored = reader.get(GatewayKey, quota_key["id"])
        assert stored is not None and (stored.quotas, stored.quota_windows, stored.rpm_limit) == ([{"window": "day", "unit": "tokens", "limit": 8}], {}, None)

    # Each call uses 5 tokens. A fixed clock keeps every call inside one minute of today.
    fixed = datetime.now(UTC).replace(second=5, microsecond=0)
    with data_plane(owned_engine, httpx.MockTransport(upstream), clock=lambda: fixed) as gateway:
        rate, tokens, quota = sdk(gateway, rate_key["key"]), sdk(gateway, token_key["key"]), sdk(gateway, quota_key["key"])
        rate.chat.completions.create(model="qwen-upstream", messages=prompt)
        rate.chat.completions.create(model="qwen-upstream", messages=prompt)
        with pytest.raises(openai.RateLimitError) as too_fast:
            rate.chat.completions.create(model="qwen-upstream", messages=prompt)
        assert (too_fast.value.code, too_fast.value.type) == ("rate_limit_exceeded", "requests")
        assert too_fast.value.response.headers["retry-after"] == "55"

        tokens.chat.completions.create(model="qwen-upstream", messages=prompt)
        with pytest.raises(openai.RateLimitError) as too_many_tokens:
            tokens.chat.completions.create(model="qwen-upstream", messages=prompt)
        assert (too_many_tokens.value.code, too_many_tokens.value.type) == ("rate_limit_exceeded", "tokens")

        # Quota of 8: the second call crosses it and completes, the third is refused.
        quota.chat.completions.create(model="qwen-upstream", messages=prompt)
        list(quota.chat.completions.create(model="qwen-upstream", messages=prompt, stream=True))
        forwarded = len(upstream.requests)
        with pytest.raises(openai.RateLimitError) as spent:
            quota.chat.completions.create(model="qwen-upstream", messages=prompt)
        assert (spent.value.code, spent.value.type) == ("insufficient_quota", "usage_limit_reached")
        assert len(upstream.requests) == forwarded == 5

    refused = [(row.key_name, row.status_code, row.error_code, row.total_tokens) for row in logs(owned_engine) if row.status_code == 429]
    assert sorted(refused) == [("quota-limited", 429, "insufficient_quota", None), ("rate-limited", 429, "rate_limit_exceeded", None), ("token-limited", 429, "rate_limit_exceeded", None)]

    # A new process starts with empty minute windows, but the quota is read back from the logs.
    with data_plane(owned_engine, httpx.MockTransport(upstream)) as restarted:
        with pytest.raises(openai.RateLimitError) as still_spent:
            sdk(restarted, quota_key["key"]).chat.completions.create(model="qwen-upstream", messages=prompt)
        assert still_spent.value.code == "insufficient_quota"
        assert len(upstream.requests) == forwarded
        sdk(restarted, rate_key["key"]).chat.completions.create(model="qwen-upstream", messages=prompt)

    with management(owned_engine, owner) as admin:
        by_name = {item["name"]: item for item in admin.get(f"{_PREFIX}/keys").json()["data"]}
        assert [(quota["used"], quota["remaining"]) for quota in by_name["quota-limited"]["quotas"]] == [(10, 0)]
        assert by_name["rate-limited"]["quotas"] == []
        # Raising the quota takes effect on the next request; clearing a limit uses explicit nulls.
        raised = admin.patch(f"{_PREFIX}/keys/{quota_key['id']}", json={"quotas": [{"window": "day", "limit": 100}]}).json()["data"]
        assert [(quota["limit"], quota["used"]) for quota in raised["quotas"]] == [(100, 10)]
        assert admin.patch(f"{_PREFIX}/keys/{quota_key['id']}", json={"quotas": [{"window": "day"}]}).status_code == 422
        cleared = admin.patch(f"{_PREFIX}/keys/{rate_key['id']}", json={"rpm_limit": None}).json()["data"]
        assert cleared["rpm_limit"] is None
        assert admin.patch(f"{_PREFIX}/catalog/models/{chat_id}", json={"max_parallel_requests": None, "rpm_limit": 600}).json()["data"]["rpm_limit"] == 600

    with data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
        completion = sdk(gateway, quota_key["key"]).chat.completions.create(model="qwen-upstream", messages=prompt)
        assert completion.usage is not None and completion.usage.total_tokens == 5

    with management(owned_engine, owner) as admin:
        overview = admin.get(f"{_PREFIX}/overview", params={"days": 1}).json()["data"]
        assert (overview["base_url"], overview["listen_port"], overview["bucket"], len(overview["series"])) == ("http://127.0.0.1:9390/v1", 9390, "hour", 24)
        assert overview["data_plane"] in {"up", "down"}
        assert overview["counts"] == {"providers": 1, "callable_models": 1, "active_keys": 3}
        totals = overview["totals"]
        assert (totals["requests"], totals["errors"], totals["total_tokens"], totals["usage_unknown"]) == (11, 4, 35, 4)
        assert totals["first_token_p50_ms"] is not None and overview["previous_requests"] == 0
        assert sum(item["requests"] for item in overview["series"]) == 11 and sum(item["errors"] for item in overview["series"]) == 4
        assert sum(item["total_tokens"] for item in overview["series"]) == totals["total_tokens"]
        assert overview["errors_by_code"] == [{"status_code": 429, "code": "insufficient_quota", "count": 2}, {"status_code": 429, "code": "rate_limit_exceeded", "count": 2}]
        assert overview["top_models"] == [{"model_id": chat_id, "name": "qwen-upstream", "provider": "VLLM", "requests": 11, "total_tokens": 35, "spend": 0.0}]
        # A self-hosted model has no listed price, so nothing was charged so far.
        assert totals["spend"] == 0
        assert {item["key_name"]: item["total_tokens"] for item in overview["top_keys"]} == {"rate-limited": 15, "token-limited": 5, "quota-limited": 15}
        assert [item["status_code"] for item in overview["recent_errors"]] == [429, 429, 429, 429]
        week = admin.get(f"{_PREFIX}/overview", params={"days": 7}).json()["data"]
        assert (week["bucket"], len(week["series"])) == ("day", 7)
        # Whole days come from the daily sums and agree with the logs of the same calls.
        assert {name: week["totals"][name] for name in ("requests", "errors", "total_tokens", "usage_unknown")} == {"requests": 11, "errors": 4, "total_tokens": 35, "usage_unknown": 4}
        assert week["series"][-1]["requests"] == 11 and week["top_models"] == overview["top_models"]
        assert {item["key_name"]: item["total_tokens"] for item in week["top_keys"]} == {"rate-limited": 15, "token-limited": 5, "quota-limited": 15}
        # Each bucket also splits its tokens by direction and its calls by model, and says how long answers took.
        for window in (overview, week):
            assert window["series_models"] == [{"model_id": chat_id, "name": "qwen-upstream", "provider": "VLLM"}]
            assert sum(item["prompt_tokens"] + item["completion_tokens"] for item in window["series"]) == window["totals"]["total_tokens"]
            assert sum(item["models"].get(chat_id, {"requests": 0})["requests"] for item in window["series"]) == 11
            assert sum(item["models"].get(chat_id, {"total_tokens": 0})["total_tokens"] for item in window["series"]) == 35
            busy = next(item for item in reversed(window["series"]) if item["requests"])
            assert busy["latency"]["p50_ms"] is not None and busy["latency"]["p50_ms"] <= busy["latency"]["p95_ms"]
            assert window["totals"]["duration_p50_ms"] is not None and window["totals"]["duration_p50_ms"] <= window["totals"]["duration_p95_ms"]
            assert all(item["latency"] is None for item in window["series"] if not item["requests"])

        # The operator prices the model; later calls carry their cost.
        assert admin.patch(f"{_PREFIX}/catalog/models/{chat_id}", json={"output_cost_per_token": "0.000002"}).status_code == 422
        priced = admin.patch(f"{_PREFIX}/catalog/models/{chat_id}", json={"input_cost_per_token": "0.000001", "output_cost_per_token": "0.000002"}).json()["data"]
        assert priced["pricing"] == {
            "source": "custom",
            "input_cost_per_token": 1e-06,
            "output_cost_per_token": 2e-06,
            "cache_read_input_token_cost": None,
            "input_cost_per_image_token": None,
            "input_cost_per_audio_token": None,
            "output_cost_per_audio_token": None,
            "input_cost_per_character": None,
            "cost_per_second": None,
            "output_cost_per_image_token": None,
            "input_cost_per_image": None,
            "output_cost_per_image": None,
            "tiered": False,
        }
        assert priced["custom_pricing"] == {"input_cost_per_token": 1e-06, "output_cost_per_token": 2e-06, "cache_read_input_token_cost": None}

    with data_plane(owned_engine, httpx.MockTransport(upstream)) as gateway:
        sdk(gateway, quota_key["key"]).chat.completions.create(model="qwen-upstream", messages=prompt)

    last = logs(owned_engine)[-1]
    # 3 prompt tokens at 1e-6 and 2 completion tokens at 2e-6.
    assert (last.cost, last.cache_read_input_tokens) == (Decimal("0.000007"), None)
    with Session(owned_engine) as reader:
        days = reader.scalars(sa.select(GatewayDailyUsage)).all()
        assert sum(row.api_requests for row in days) == len(logs(owned_engine)) == sum(row.successful_requests + row.failed_requests for row in days)
        assert sum(row.spend for row in days) == Decimal("0.000007")
        assert sum(row.total_tokens for row in days) == sum(row.total_tokens or 0 for row in logs(owned_engine))

    with management(owned_engine, owner) as admin:
        for window in (1, 7):
            spent = admin.get(f"{_PREFIX}/overview", params={"days": window}).json()["data"]
            assert spent["totals"]["spend"] == pytest.approx(7e-06) and spent["top_models"][0]["spend"] == pytest.approx(7e-06)
            assert sum(item["spend"] for item in spent["series"]) == pytest.approx(7e-06)
        newest = admin.get(f"{_PREFIX}/logs", params={"page_size": 1}).json()["data"]["items"][0]
        assert newest["cost"] == pytest.approx(7e-06)
        # Clearing the price returns the model to the cost map, which does not list it.
        cleared_price = admin.patch(f"{_PREFIX}/catalog/models/{chat_id}", json={"input_cost_per_token": None, "output_cost_per_token": None}).json()["data"]
        assert cleared_price["pricing"] is None and cleared_price["custom_pricing"] is None

    # Retention deletes the oldest logs in batches; the daily sums stay.
    async_engine = create_async_engine(owned_engine.url)
    store = SqlGatewayStore(async_sessionmaker(async_engine, expire_on_commit=False))

    async def prune() -> tuple[int, int, int]:
        try:
            cutoff = datetime.now(UTC) + timedelta(minutes=1)
            return await store.delete_logs_before(cutoff - timedelta(days=1), 100), await store.delete_logs_before(cutoff, 5), await store.delete_logs_before(cutoff, 100)
        finally:
            await async_engine.dispose()

    total = len(logs(owned_engine))
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None) as runner:
        assert runner.run(prune()) == (0, 5, total - 5)
    assert logs(owned_engine) == []
    with Session(owned_engine) as reader:
        assert reader.scalar(sa.select(sa.func.sum(GatewayDailyUsage.api_requests))) == total
