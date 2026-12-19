#
#  Copyright 2026 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#

import json
import types
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any

import pytest
from google.cloud.bigquery import QueryJobConfig, SchemaField

from common.data_source.bigquery_connector import BigQueryConnector
from common.data_source.config import DocumentSource
from common.data_source.exceptions import (
    ConnectorMissingCredentialError,
    ConnectorValidationError,
)

# ---------------------------------------------------------------------------
# Fakes for the google-cloud-bigquery client surface
# ---------------------------------------------------------------------------


class _FakeJob:
    def __init__(self, rows: list[Any] | None = None, schema: list[SchemaField] | None = None, total_bytes: int = 123) -> None:
        self._rows = rows if rows is not None else []
        self.schema = schema or []
        self.total_bytes_processed = total_bytes

    def result(self, page_size: int | None = None) -> Any:
        return iter(self._rows)


class _FakeClient:
    def __init__(self, rows: list[Any] | None = None, result_schema: list[SchemaField] | None = None, table_schema: list[SchemaField] | None = None) -> None:
        self._rows = rows if rows is not None else []
        self._result_schema = result_schema or []
        self._table_schema = table_schema or []
        self.queries = []

    def query(self, query: str, job_config: QueryJobConfig, location: str | None = None) -> _FakeJob:
        self.queries.append((query, job_config, location))
        return _FakeJob(rows=self._rows, schema=self._result_schema)

    def get_table(self, ref: str) -> types.SimpleNamespace:
        return types.SimpleNamespace(schema=self._table_schema)


SERVICE_ACCOUNT = {"type": "service_account", "client_email": "reader@example.com", "private_key": "fixture", "token_uri": "https://oauth2.googleapis.com/token"}


def _make_connector(client: _FakeClient | None = None, **overrides: Any) -> BigQueryConnector:
    kwargs = {
        "project_id": "my-proj",
        "dataset_id": "ds",
        "table_id": "tbl",
        "content_columns": "name,description",
        "metadata_columns": "status",
        "id_column": "id",
        "timestamp_column": None,
        "batch_size": 2,
    }
    kwargs.update(overrides)
    connector = BigQueryConnector(**kwargs)
    connector._credentials = {"service_account_info": SERVICE_ACCOUNT}
    if client is not None:
        connector._client = client
    return connector


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------


def test_load_credentials_accepts_json_string() -> None:
    connector = BigQueryConnector(project_id="p", content_columns="name")
    connector.load_credentials({"service_account_json": json.dumps(SERVICE_ACCOUNT)})
    assert connector._credentials["service_account_info"] == SERVICE_ACCOUNT


def test_load_credentials_accepts_dict() -> None:
    connector = BigQueryConnector(project_id="p", content_columns="name")
    connector.load_credentials({"service_account_json": SERVICE_ACCOUNT})
    assert connector._credentials["service_account_info"] == SERVICE_ACCOUNT


def test_missing_credentials_raises() -> None:
    connector = BigQueryConnector(project_id="p", content_columns="name")
    with pytest.raises(ConnectorMissingCredentialError):
        connector.load_credentials({})


def test_invalid_credentials_json_raises() -> None:
    connector = BigQueryConnector(project_id="p", content_columns="name")
    with pytest.raises(ConnectorMissingCredentialError):
        connector.load_credentials({"service_account_json": "{not-json"})


# ---------------------------------------------------------------------------
# Query construction
# ---------------------------------------------------------------------------


def test_table_query_quotes_identifiers() -> None:
    connector = _make_connector()
    assert connector._build_base_query() == "SELECT * FROM `my-proj.ds.tbl`"


def test_custom_query_strips_trailing_semicolon() -> None:
    connector = _make_connector(query="SELECT * FROM t WHERE x = 1;")
    assert connector._build_base_query() == "SELECT * FROM t WHERE x = 1"


def test_missing_table_and_query_raises() -> None:
    connector = _make_connector(dataset_id="", table_id="", query="")
    with pytest.raises(ConnectorValidationError):
        connector._build_base_query()


def test_time_filtered_query_compound_cursor_with_id_column() -> None:
    client = _FakeClient(table_schema=[SchemaField("updated_at", "TIMESTAMP"), SchemaField("id", "STRING")])
    connector = _make_connector(client=client, timestamp_column="updated_at", id_column="id")
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = datetime(2026, 2, 1, tzinfo=UTC)

    query, params = connector._build_time_filtered_query(connector._build_base_query(), start, end, start_id="last-id")

    assert "(multirag_src.updated_at > @start_cursor OR (multirag_src.updated_at = @start_cursor AND multirag_src.id > @start_cursor_id))" in query
    assert "multirag_src.updated_at <= @end_cursor" in query
    assert [(p.name, p.type_, p.value) for p in params] == [
        ("start_cursor", "TIMESTAMP", start),
        ("start_cursor_id", "STRING", "last-id"),
        ("end_cursor", "TIMESTAMP", end),
    ]


def test_time_filtered_query_uses_gte_without_id_column() -> None:
    client = _FakeClient(table_schema=[SchemaField("updated_at", "TIMESTAMP")])
    connector = _make_connector(client=client, timestamp_column="updated_at", id_column=None)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = datetime(2026, 2, 1, tzinfo=UTC)

    query, params = connector._build_time_filtered_query(connector._build_base_query(), start, end)

    assert "multirag_src.updated_at >= @start_cursor" in query
    assert "multirag_src.updated_at <= @end_cursor" in query
    assert [(p.name, p.type_, p.value) for p in params] == [
        ("start_cursor", "TIMESTAMP", start),
        ("end_cursor", "TIMESTAMP", end),
    ]


def test_cursor_param_type_resolves_for_date_and_int() -> None:
    date_client = _FakeClient(table_schema=[SchemaField("d", "DATE")])
    int_client = _FakeClient(table_schema=[SchemaField("n", "INTEGER")])

    date_conn = _make_connector(client=date_client, timestamp_column="d")
    int_conn = _make_connector(client=int_client, timestamp_column="n")

    assert date_conn._resolve_cursor_param_type() == "DATE"
    assert int_conn._resolve_cursor_param_type() == "INT64"


def test_unsupported_cursor_type_raises() -> None:
    client = _FakeClient(table_schema=[SchemaField("ts", "BOOL")])
    connector = _make_connector(client=client, timestamp_column="ts")
    with pytest.raises(ConnectorValidationError):
        connector._resolve_cursor_param_type()


def test_slim_query_uses_id_column() -> None:
    connector = _make_connector()
    slim = connector._build_slim_query(connector._build_base_query())
    assert "multirag_src.id" in slim


# ---------------------------------------------------------------------------
# Value rendering & row conversion
# ---------------------------------------------------------------------------


def test_value_serialization_types() -> None:
    assert BigQueryConnector._render_content_value(Decimal("1.50")) == "1.50"
    assert BigQueryConnector._render_content_value(b"binary") is None
    assert BigQueryConnector._render_content_value(date(2026, 1, 2)) == "2026-01-02"
    assert BigQueryConnector._render_content_value(time(3, 4, 5)) == "03:04:05"
    assert BigQueryConnector._render_content_value({"a": 1, "b": [1, 2]}) == '{"a": 1, "b": [1, 2]}'
    assert BigQueryConnector._render_content_value("POINT(1 2)") == "POINT(1 2)"  # GEOGRAPHY WKT passes through

    # Metadata base64-encodes bytes instead of skipping.
    assert BigQueryConnector._render_metadata_value(b"hi") == "aGk="


def test_row_to_document_content_metadata_id_timestamp() -> None:
    connector = _make_connector(timestamp_column="updated_at")
    ts = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)
    row = {
        "id": 42,
        "name": "Acme",
        "description": "A company",
        "status": "active",
        "updated_at": ts,
    }

    doc = connector._row_to_document(row)

    assert doc.id == "bigquery:my-proj:ds.tbl:42"
    assert "【name】:\nAcme" in doc.blob.decode("utf-8")
    assert "【description】:\nA company" in doc.blob.decode("utf-8")
    assert doc.metadata == {"status": "active"}
    assert doc.source == DocumentSource.BIGQUERY
    assert doc.extension == ".txt"
    assert doc.doc_updated_at == ts
    assert doc.semantic_identifier == "Acme"


def test_document_id_falls_back_to_content_hash_without_id_column() -> None:
    connector = _make_connector(id_column=None)
    row = {"name": "Acme", "description": "A company", "status": "active"}
    doc_id = connector._build_document_id_from_row(row)
    assert doc_id.startswith("bigquery:my-proj:ds.tbl:")
    assert len(doc_id.rsplit(":", 1)[1]) == 32  # md5 hex


def test_custom_query_mode_id_prefix() -> None:
    connector = _make_connector(dataset_id="", table_id="", query="SELECT * FROM t")
    row = {"id": 7, "name": "x"}
    assert connector._build_document_id_from_row(row) == "bigquery:my-proj:query:7"


# ---------------------------------------------------------------------------
# Batching & cursor round-trip
# ---------------------------------------------------------------------------


def test_batches_accumulate_to_batch_size() -> None:
    rows = [{"id": i, "name": f"n{i}", "description": "d", "status": "s"} for i in range(5)]
    client = _FakeClient(rows=rows)
    connector = _make_connector(client=client, batch_size=2)

    batches = list(connector.load_from_state())

    assert [len(b) for b in batches] == [2, 2, 1]


def test_cursor_serialize_deserialize_roundtrip() -> None:
    dt = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    d = date(2026, 1, 1)
    t = time(12, 0)
    dec = Decimal("1.23")

    assert BigQueryConnector.deserialize_cursor_value(BigQueryConnector.serialize_cursor_value(dt)) == dt
    assert BigQueryConnector.deserialize_cursor_value(BigQueryConnector.serialize_cursor_value(d)) == d
    assert BigQueryConnector.deserialize_cursor_value(BigQueryConnector.serialize_cursor_value(t)) == t
    assert BigQueryConnector.deserialize_cursor_value(BigQueryConnector.serialize_cursor_value(dec)) == dec
    assert BigQueryConnector.serialize_cursor_value(42) == 42
    assert BigQueryConnector.deserialize_cursor_value(42) == 42


def test_load_from_cursor_range_empty_without_end() -> None:
    connector = _make_connector(timestamp_column="updated_at")
    assert list(connector.load_from_cursor_range(start_value=None, end_value=None)) == []


def test_load_from_cursor_range_empty_when_end_not_after_start() -> None:
    connector = _make_connector(timestamp_column="updated_at")
    start = datetime(2026, 2, 1, tzinfo=UTC)
    end = datetime(2026, 1, 1, tzinfo=UTC)
    assert list(connector.load_from_cursor_range(start, end)) == []


# ---------------------------------------------------------------------------
# Slim docs & validation
# ---------------------------------------------------------------------------


def test_slim_docs_use_id_column() -> None:
    rows = [{"id": 1}, {"id": 2}]
    client = _FakeClient(rows=rows)
    connector = _make_connector(client=client, batch_size=10)

    slim_batches = list(connector.retrieve_all_slim_docs_perm_sync())
    ids = [doc.id for batch in slim_batches for doc in batch]

    assert ids == ["bigquery:my-proj:ds.tbl:1", "bigquery:my-proj:ds.tbl:2"]


def test_validation_detects_missing_content_column() -> None:
    client = _FakeClient(table_schema=[SchemaField("other", "STRING")])
    connector = _make_connector(client=client, content_columns="name")
    with pytest.raises(ConnectorValidationError, match="name"):
        connector.validate_connector_settings()


def test_validation_detects_missing_metadata_column() -> None:
    client = _FakeClient(table_schema=[SchemaField("name", "STRING")])
    connector = _make_connector(client=client, content_columns="name", metadata_columns="status")
    with pytest.raises(ConnectorValidationError, match="status"):
        connector.validate_connector_settings()


def test_validation_detects_missing_id_column() -> None:
    client = _FakeClient(table_schema=[SchemaField("name", "STRING")])
    connector = _make_connector(client=client, content_columns="name", metadata_columns="", id_column="id")
    with pytest.raises(ConnectorValidationError, match="id"):
        connector.validate_connector_settings()


def test_validation_detects_missing_timestamp_column() -> None:
    client = _FakeClient(table_schema=[SchemaField("name", "STRING")])
    connector = _make_connector(client=client, content_columns="name", metadata_columns="", id_column="", timestamp_column="ts")
    with pytest.raises(ConnectorValidationError, match="ts"):
        connector.validate_connector_settings()


def test_validation_detects_unsupported_cursor_type_early() -> None:
    client = _FakeClient(table_schema=[SchemaField("name", "STRING"), SchemaField("ts", "BOOL")])
    connector = _make_connector(client=client, content_columns="name", metadata_columns="", id_column="", timestamp_column="ts")
    with pytest.raises(ConnectorValidationError, match="not supported as a cursor"):
        connector.validate_connector_settings()


def test_validation_missing_credentials_raises() -> None:
    connector = BigQueryConnector(project_id="p", content_columns="name")
    with pytest.raises(ConnectorMissingCredentialError):
        connector.validate_connector_settings()


def test_validation_dry_run_failure_becomes_validation_error() -> None:
    class _FailingClient(_FakeClient):
        def query(self, query: str, job_config: QueryJobConfig, location: str | None = None) -> _FakeJob:
            raise RuntimeError("bad query / would scan too much")

    connector = _make_connector(client=_FailingClient())
    with pytest.raises(ConnectorValidationError):
        connector.validate_connector_settings()


@pytest.mark.parametrize(
    "invalid",
    [
        {"project_id": "bad`project"},
        {"timestamp_column": "x,y"},
        {"content_columns": "name)"},
        {"query": "SELECT 1; SELECT 2"},
        {"query": "DELETE FROM tbl"},
        {"batch_size": False},
        {"page_size": 0},
        {"maximum_bytes_billed": -1},
        {"job_timeout_ms": "invalid"},
        {"use_query_cache": "yes"},
        {"credentials": {"service_account_json": SERVICE_ACCOUNT | {"token_uri": "https://other.invalid/token"}}},
        {"credentials": {"service_account_json": SERVICE_ACCOUNT | {"universe_domain": "invalid"}}},
    ],
)
def test_invalid_configuration_is_rejected(invalid: dict[str, Any]) -> None:
    with pytest.raises(ConnectorValidationError):
        BigQueryConnector.build_connector({"project_id": "p", "query": "SELECT 1 AS name", "content_columns": "name", "credentials": {"service_account_json": SERVICE_ACCOUNT}} | invalid)


def test_query_job_controls_and_dry_run_billing_limit() -> None:
    client = _FakeClient()
    connector = _make_connector(client=client, maximum_bytes_billed=55, job_timeout_ms=6500)
    with pytest.raises(ConnectorValidationError, match="exceeds"):
        connector.validate_connector_settings()
    control, dry = (item[1] for item in client.queries)
    assert control.use_query_cache and dry.dry_run and not dry.use_query_cache
    for config in (control, dry):
        assert config.maximum_bytes_billed == 55 and config.to_api_repr()["jobTimeoutMs"] == "6500" and not config.use_legacy_sql


def test_validation_does_not_echo_private_material() -> None:
    connector = _make_connector()
    with pytest.raises(ConnectorValidationError) as error:
        connector.validate_connector_settings()
    assert SERVICE_ACCOUNT["private_key"] not in str(error.value)


@pytest.mark.parametrize("row", [{"id": 1}, {"name": "item", "id": None}, {"name": "item", "id": " "}])
def test_bad_rows_abort_the_sync(row: dict[str, Any]) -> None:
    with pytest.raises(ConnectorValidationError):
        list(_make_connector(client=_FakeClient(rows=[row])).load_from_state())


def test_null_cursor_aborts_the_sync() -> None:
    with pytest.raises(ConnectorValidationError, match="NULL"):
        _make_connector(client=_FakeClient(rows=[(9, 1, 1)]), timestamp_column="ts").prepare_sync_state()
