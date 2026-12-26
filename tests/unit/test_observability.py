"""common/observability.py 单元测试（方案 §8-1）。

关闭、初始化失败回退、启用后幂等与进程退出排空。真实埋点在独立进程中验证，避免改变测试进程的全局状态。
"""

import sys

import pytest

from common import observability
from common.app_config import AppConfig, ObservabilityConfig


@pytest.fixture
def fresh_state(monkeypatch):
    """隔离模块级幂等守卫，避免测试间串扰。"""
    monkeypatch.setattr(observability, "_initialized", False)
    yield


class TestObservabilityConfig:
    def test_defaults(self):
        conf = ObservabilityConfig()

        assert conf.enabled is False
        assert conf.otlp_endpoint == "http://localhost:4317"
        assert conf.service_name == ""

    def test_section_wired_into_app_config(self):
        cfg = AppConfig.model_validate({"observability": {"enabled": False, "otlp_endpoint": "http://collector:4317"}})

        assert cfg.observability.otlp_endpoint == "http://collector:4317"


class TestInitOtelDisabled:
    def test_disabled_is_a_noop(self, fresh_state, monkeypatch):
        cfg = AppConfig.model_validate({"observability": {"enabled": False}})
        monkeypatch.setattr("common.app_config.get_app_config", lambda: cfg)

        observability.init_otel()

        # 未置位幂等标记（下次调用仍会重读配置），也未设置全局 TracerProvider
        assert observability._initialized is False
        from opentelemetry import trace
        from opentelemetry.sdk.trace import TracerProvider

        assert not isinstance(trace.get_tracer_provider(), TracerProvider)


class TestServiceNameDerivation:
    @pytest.mark.parametrize(
        ("argv", "expected"),
        [
            (["/path/to/task_executor.py"], "multirag-task-executor"),
            (["/path/multirag_server.py"], "multirag-server"),
            (["pytest"], "multirag"),
        ],
    )
    def test_derive_from_argv(self, monkeypatch, argv, expected):
        monkeypatch.setattr(sys, "argv", argv)

        assert observability._derive_service_name() == expected


def test_otel_rolls_back_failed_start_and_drains_at_process_exit() -> None:
    """Run the real instrumentors in a separate process so they cannot patch this test runner."""
    import os
    import subprocess
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path

    import grpc
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest, ExportTraceServiceResponse
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2_grpc import TraceServiceServicer, add_TraceServiceServicer_to_server

    exported: list[tuple[str, str]] = []

    class Collector(TraceServiceServicer):
        def Export(self, request: ExportTraceServiceRequest, context: grpc.ServicerContext) -> ExportTraceServiceResponse:
            for resource in request.resource_spans:
                service = next(a.value.string_value for a in resource.resource.attributes if a.key == "service.name")
                exported.extend((service, span.name) for scope in resource.scope_spans for span in scope.spans)
            return ExportTraceServiceResponse()

    program = """
import logging
from unittest.mock import patch
from common import observability
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor

logging.basicConfig(level=logging.INFO)
with patch.object(RedisInstrumentor, "instrument", side_effect=RuntimeError("test failure")):
    try:
        observability.init_otel()
    except RuntimeError as exc:
        assert str(exc) == "test failure"
    else:
        raise AssertionError("failed instrumentation was ignored")
    assert not observability._initialized
    assert not FastAPIInstrumentor().is_instrumented_by_opentelemetry
observability.init_otel()
first = trace.get_tracer_provider()
observability.init_otel()
assert trace.get_tracer_provider() is first
assert FastAPIInstrumentor().is_instrumented_by_opentelemetry
from fastapi import FastAPI
from fastapi.testclient import TestClient

app = FastAPI()
@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}

with TestClient(app) as client:
    assert client.get("/health").json() == {"status": "ok"}
with trace.get_tracer("lifecycle-test").start_as_current_span("drain-at-exit"):
    pass
"""
    with ThreadPoolExecutor(max_workers=2) as threads:
        server = grpc.server(threads)
        add_TraceServiceServicer_to_server(Collector(), server)
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("OTEL_", "MULTIRAG_OBSERVABILITY__"))}
        env.update(
            MULTIRAG_OBSERVABILITY__ENABLED="true",
            MULTIRAG_OBSERVABILITY__OTLP_ENDPOINT=f"http://127.0.0.1:{port}/?key=private-marker",
            OTEL_SERVICE_NAME="multirag-test",
            OTEL_BSP_SCHEDULE_DELAY="60000",
        )
        try:
            proc = subprocess.run([sys.executable, "-c", program], cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=40, env=env)
            assert proc.returncode == 0, proc.stderr
            assert "private-marker" not in proc.stderr and proc.stderr.count("OTel tracing enabled") == 1
            assert exported.count(("multirag-test", "drain-at-exit")) == 1
            assert exported.count(("multirag-test", "GET /health")) == 1
        finally:
            server.stop(0).wait(timeout=5)


def test_invalid_export_address_cannot_leak_userinfo_or_mark_initialized(monkeypatch: pytest.MonkeyPatch, fresh_state: None) -> None:
    cfg = AppConfig.model_validate({"observability": {"enabled": True, "otlp_endpoint": "https://user:private@collector:4317"}})
    monkeypatch.setattr("common.app_config.get_app_config", lambda: cfg)
    with pytest.raises(ValueError, match=r"^Invalid observability\.otlp_endpoint$"):
        observability.init_otel()
    assert not observability._initialized
    assert ObservabilityConfig(otlp_endpoint="https://[::1]:4317").grpc_target() == ("::1", 4317, True)


@pytest.mark.parametrize(
    ("endpoint", "general", "trace_override", "secure"),
    [
        ("collector:4317", None, None, True),
        ("collector:4317", "true", None, False),
        ("collector:4317", "false", "true", False),
        ("http://collector:4317", "false", None, True),
        ("http://collector:4317", "true", "false", True),
        ("https://collector:4317", "true", "true", True),
    ],
)
def test_collector_transport_matches_sdk(monkeypatch: pytest.MonkeyPatch, endpoint: str, general: str | None, trace_override: str | None, secure: bool) -> None:
    for name, value in (("OTEL_EXPORTER_OTLP_INSECURE", general), ("OTEL_EXPORTER_OTLP_TRACES_INSECURE", trace_override)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    assert ObservabilityConfig(otlp_endpoint=endpoint).grpc_target() == ("collector", 4317, secure)
