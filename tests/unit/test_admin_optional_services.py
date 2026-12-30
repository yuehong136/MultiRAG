"""Optional service probes must be opt-in and never return credentials or remote errors."""

import importlib
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from api.utils import health_utils
from common.app_config import AppConfig, ClickHouseConfig


@pytest.fixture
def admin_inventory(monkeypatch: pytest.MonkeyPatch) -> tuple[ModuleType, ModuleType]:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "admin/server"))
    config = importlib.import_module("config")
    services = importlib.import_module("services")
    monkeypatch.setattr(config.SERVICE_CONFIGS, "configs", [])
    return config, services


def test_disabled_clickhouse_is_not_a_dependency(admin_inventory: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch) -> None:
    config, _ = admin_inventory
    for section in ({}, {"clickhouse": {"enabled": "false", "host": "unused"}}):
        monkeypatch.setattr(config, "read_config", lambda _: section)
        assert not config.load_configurations("service_conf.yaml")

    def forbidden(**kwargs: Any) -> None:
        pytest.fail("disabled service tried to open a connection")

    monkeypatch.setattr(httpx, "Client", forbidden)
    assert health_utils.check_olap_alive(AppConfig().clickhouse) == {"status": "unknown"}


def test_clickhouse_inventory_and_active_database(admin_inventory: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch) -> None:
    config, services = admin_inventory
    section = {"enabled": True, "host": "analytics", "user": "test-user", "password": "test-key", "database": "private-db", "port": 9000, "http_port": 8443, "secure": True}
    monkeypatch.setattr(config, "read_config", lambda _: {"clickhouse": section})
    inventory = config.load_configurations("service_conf.yaml")
    config.SERVICE_CONFIGS.configs = inventory
    assert len(inventory) == 1
    assert "test-key" not in repr(inventory)
    assert "connection" not in inventory[0].model_dump()
    requests: list[httpx.Request] = []
    client = httpx.Client

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"26.5.5.8\n")

    def transport(**kwargs: Any) -> httpx.Client:
        assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
        return client(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "Client", transport)
    rows = services.ServiceMgr.get_all_services()
    (row,) = rows
    assert row == {"type": "olap", "name": "clickhouse", "host": "analytics", "port": 8443, "status": "alive", "elapsed": row["elapsed"], "message": ""}
    assert row["elapsed"].isdecimal()
    detail = services.ServiceMgr.get_service_details("clickhouse")
    (typed,) = services.ServiceMgr.get_services_by_type("olap")
    for current in (detail, typed):
        assert current["elapsed"].isdecimal() and {**current, "elapsed": row["elapsed"]} == row
    assert len(requests) == 3
    for request in requests:
        assert str(request.url) == "https://analytics:8443/"
        assert request.method == "POST" and request.content == b"SELECT version() FORMAT TabSeparated"
        assert request.headers["X-ClickHouse-User"] == "test-user"
        assert request.headers["X-ClickHouse-Key"] == "test-key"
        assert request.headers["X-ClickHouse-Database"] == "private-db"
    assert not any(value in json.dumps(detail) for value in ("private-db", "test-key", "test-user"))


@pytest.mark.parametrize("status", [200, 307, 401, 500, None])
def test_unconfirmed_response_cannot_expose_body_or_redirect(monkeypatch: pytest.MonkeyPatch, status: int | None) -> None:
    client = httpx.Client
    urls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        if status is None:
            raise httpx.ConnectError("sensitive upstream details")
        return httpx.Response(status, headers={"location": "https://elsewhere.invalid"}, content=b"not a version, sensitive upstream details")

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs))
    assert health_utils.check_olap_alive(ClickHouseConfig(enabled=True)) == {"status": "timeout"}
    assert urls == ["http://localhost:18123/"]


def test_tracing_inventory_checks_the_grpc_service(admin_inventory: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    import grpc
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest, ExportTraceServiceResponse
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2_grpc import TraceServiceServicer, add_TraceServiceServicer_to_server

    calls: list[int] = []

    class Collector(TraceServiceServicer):
        def Export(self, request: ExportTraceServiceRequest, context: grpc.ServicerContext) -> ExportTraceServiceResponse:
            calls.append(len(request.resource_spans))
            if len(calls) > 1:
                context.abort(grpc.StatusCode.UNAVAILABLE, "private response")
            return ExportTraceServiceResponse()

    config, services = admin_inventory
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_INSECURE", "true")
    section: dict[str, Any] = {"enabled": False}
    monkeypatch.setattr(config, "read_config", lambda _: {"observability": section})
    assert config.load_configurations("service_conf.yaml") == []
    with ThreadPoolExecutor(max_workers=2) as threads:
        server = grpc.server(threads)
        add_TraceServiceServicer_to_server(Collector(), server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        try:
            section.update(enabled=True, otlp_endpoint=f"http://127.0.0.1:{port}/?label=private")
            config.SERVICE_CONFIGS.configs = config.load_configurations("service_conf.yaml")
            rows = services.ServiceMgr.get_all_services()
            (row,) = rows
            assert row["elapsed"].isdecimal()
            assert row == {"host": "127.0.0.1", "port": port, "name": "jaeger", "type": "tracing", "status": "alive", "elapsed": row["elapsed"], "message": ""}
            detail = services.ServiceMgr.get_service_details("jaeger")
            assert detail["status"] == "timeout" and "private" not in json.dumps(detail)
            assert calls == [0, 0]
        finally:
            server.stop(0).wait(timeout=5)


@pytest.mark.parametrize("endpoint", ["invalid", "https://[", "http://private@host:4317", "http://private:65536"])
def test_bad_tracing_endpoint_is_unavailable_without_exposure(admin_inventory: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch, endpoint: str) -> None:
    config, services = admin_inventory
    monkeypatch.setattr(config, "read_config", lambda _: {"observability": {"enabled": True, "otlp_endpoint": endpoint}})
    config.SERVICE_CONFIGS.configs = config.load_configurations("service_conf.yaml")
    detail = services.ServiceMgr.get_service_details("jaeger")
    assert detail["status"] == "timeout" and "private" not in json.dumps(detail)


@pytest.mark.parametrize("host", ["http://user:private@host", "private?key=1", "private:9000", "host/private", "invalid host"])
def test_analytics_inventory_does_not_echo_malformed_hosts(admin_inventory: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    config, services = admin_inventory
    monkeypatch.setattr(config, "read_config", lambda _: {"clickhouse": {"enabled": True, "host": host}})
    config.SERVICE_CONFIGS.configs = config.load_configurations("service_conf.yaml")
    result = services.ServiceMgr.get_service_details("clickhouse")
    assert (result["status"], result["host"], result["port"]) == ("timeout", "-", 0)
    assert host not in json.dumps(result)


@pytest.mark.parametrize("secret", ["123456", "true", "", "null"])
def test_analytics_environment_preserves_literal_credentials(monkeypatch: pytest.MonkeyPatch, secret: str) -> None:
    from common.config_utils import _apply_env_overlay

    monkeypatch.setenv("MULTIRAG_CLICKHOUSE__PASSWORD", secret)
    configuration: dict[str, Any] = {}
    _apply_env_overlay(configuration)
    assert ClickHouseConfig.model_validate(configuration["clickhouse"]).password.get_secret_value() == secret


def test_cache_queue_and_worker_inventory(admin_inventory: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch) -> None:
    config, services = admin_inventory
    data = {
        "redis": {"host": "localhost:6380", "db": 2},
        "nats": {"host": "localhost", "port": 4223},
        "task_executor": {"message_queue_type": "redis"},
        "ingestor": {"mq_type": "nats"},
    }
    monkeypatch.setattr(config, "read_config", lambda _: data)
    config.SERVICE_CONFIGS.configs = config.load_configurations("service_conf.yaml")
    monkeypatch.setattr(health_utils, "get_redis_info", lambda: {"status": "alive"})
    monkeypatch.setattr(health_utils, "get_nats_info", lambda host, port: {"status": "timeout" if (host, port) == ("localhost", 4223) else "unknown"})
    monkeypatch.setattr(health_utils, "check_task_executor_alive", lambda: {"status": "timeout"})
    inventory = services.ServiceMgr.get_all_services()
    assert [(row["name"], row["type"], row["status"]) for row in inventory] == [
        ("redis", "cache", "alive"),
        ("nats", "message_queue", "timeout"),
        ("task_executor", "task_executor", "timeout"),
    ]
    assert services.ServiceMgr.get_services_by_type("cache")[0]["name"] == "redis"
    assert services.ConfigMgr.get_all()[0]["extra"] == {"database": 2}
    assert [row["name"] for row in services.ServiceMgr.get_services_by_type("message_queue")] == ["nats"]
    assert services.ServiceMgr.get_service_details("task_executor")["type"] == "task_executor"
    assert services.ConfigMgr.get_all()[2]["extra"] == {"message_queue_type": "redis"}


@pytest.mark.parametrize(
    ("endpoint", "host", "port"),
    [
        ("", "s3.amazonaws.com", 443),
        ("https://store.example/s3", "store.example", 443),
        ("http://storage.local", "storage.local", 80),
        ("http://[::1]:9876", "::1", 9876),
        ("http://127.0.0.1:9000", "127.0.0.1", 9000),
        ("https://[::2]", "::2", 443),
        ("http://[::1", "-", 0),
        ("http://host:bad", "-", 0),
        ("http://host:", "-", 0),
        ("http://host:65536", "-", 0),
        ("https://host:0", "-", 0),
        ("https://user:private@host", "-", 0),
        ("https://host?token=private", "-", 0),
        ("https://host#private", "-", 0),
        ("file:///private", "-", 0),
    ],
)
def test_s3_inventory_only_exposes_a_valid_address(
    admin_inventory: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, endpoint: str, host: str, port: int
) -> None:
    config, services = admin_inventory
    monkeypatch.setenv("STORAGE_IMPL", "AWS_S3")
    monkeypatch.setattr(config, "read_config", lambda _: {"s3": {"endpoint_url": endpoint, "access_key": "private", "secret_key": "private", "session_token": "private", "bucket": "private"}})
    config.SERVICE_CONFIGS.configs = config.load_configurations("unused")
    (row,) = config.SERVICE_CONFIGS.configs
    assert row.host == host and row.port == port and row.store_type == "s3"
    assert "private" not in repr(row) + caplog.text

    def probe() -> dict[str, str]:
        assert host != "-"
        return {"status": "alive"}

    monkeypatch.setattr(health_utils, "check_s3_alive", probe)
    (published,) = services.ServiceMgr.get_all_services()
    assert published["status"] == ("timeout" if host == "-" else "alive")
    assert published["type"] == "storage_engine" and "extra" not in published
    assert services.ConfigMgr.get_all()[0]["extra"] == {"store_type": "s3"}
    assert "private" not in json.dumps(published)


@pytest.mark.parametrize(("storage", "expected"), [("MINIO", "minio"), ("AWS_S3", "s3"), ("aws_s3", "s3"), ("OSS", "")])
def test_file_store_uses_names_and_probes_only_the_selected_provider(admin_inventory: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch, storage: str, expected: str) -> None:
    config, services = admin_inventory
    monkeypatch.setenv("STORAGE_IMPL", storage)
    monkeypatch.setattr(config, "read_config", lambda _: {"minio": {"host": "unused:9000", "user": "private", "password": "private"}, "s3": {"endpoint_url": "https://s3.example"}})
    config.SERVICE_CONFIGS.configs = config.load_configurations("unused")
    observed = []

    def note(name: str) -> dict[str, str]:
        observed.append(name)
        return {"status": "alive"}

    monkeypatch.setattr(health_utils, "check_minio_alive", lambda: note("minio"))
    monkeypatch.setattr(health_utils, "check_s3_alive", lambda: note("s3"))
    result = services.ServiceMgr.get_all_services()
    typed = services.ServiceMgr.get_services_by_type("storage_engine")
    assert len(result) == len(typed) == int(bool(expected))
    if expected:
        detail = services.ServiceMgr.get_service_details(expected)
        assert all(x["name"] == expected and "id" not in x and x["type"] == "storage_engine" and "private" not in json.dumps(x) for x in [result[0], typed[0], detail])
    assert observed == ([expected] * 3 if expected else [])
    with pytest.raises(services.AdminException):
        services.ServiceMgr.get_service_details(str(len(result)))


@pytest.mark.parametrize("ok", [True, False])
def test_s3_health_never_forwards_service_details(monkeypatch: pytest.MonkeyPatch, ok: bool) -> None:
    monkeypatch.setattr(health_utils, "check_storage", lambda: (ok, {"error": "private", "elapsed": "1.5", "health": {"bucket": "private"}}))
    result = health_utils.check_s3_alive()
    assert result["status"] == ("alive" if ok else "timeout")
    assert result["message"] and "private" not in repr(result)


@pytest.mark.parametrize(("status", "reason"), [(404, "bucket not found"), (403, "access denied"), (503, "service unavailable"), (0, "transport error")])
@pytest.mark.parametrize("bucket", ["private-storage", ""])
def test_s3_probe_sanitizes_sdk_failures(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, bucket: str, status: int, reason: str) -> None:
    import inspect
    from unittest.mock import Mock

    from botocore.exceptions import ClientError, EndpointConnectionError

    from common import settings
    from core.utils import s3_conn

    adapter = inspect.getclosurevars(s3_conn.MultiRAGS3).nonlocals["cls"]
    client = Mock()
    operation = client.head_bucket if bucket else client.list_buckets
    if status:
        operation.side_effect = ClientError({"ResponseMetadata": {"HTTPStatusCode": status}, "Error": {"Message": "private diagnostic", "Code": "private"}}, "S3")
    else:
        operation.side_effect = EndpointConnectionError(endpoint_url="https://private.example")
    monkeypatch.setattr(s3_conn.boto3, "client", lambda *args, **kwargs: client)
    monkeypatch.setattr(settings, "S3", {"bucket": bucket})
    monkeypatch.setattr(settings, "STORAGE_IMPL", adapter())
    result = health_utils.check_s3_alive()
    assert result == {"status": "timeout", "message": "S3 health check failed."}
    assert reason in caplog.text and "private" not in caplog.text
    operation.assert_called_once_with(**({"Bucket": bucket} if bucket else {}))
    assert len(client.mock_calls) == 1
