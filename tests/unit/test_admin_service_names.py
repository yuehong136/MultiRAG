from __future__ import annotations

import importlib
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType

import pytest

from api.utils import health_utils


@pytest.fixture
def admin_services(monkeypatch: pytest.MonkeyPatch) -> tuple[ModuleType, ModuleType]:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "admin/server"))
    config = importlib.import_module("config")
    services = importlib.import_module("services")
    monkeypatch.setattr(config.SERVICE_CONFIGS, "configs", None)
    return config, services


def test_inventory_reload_and_safe_exports(admin_services: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    config, services = admin_services
    for read in (services.ServiceMgr.get_all_services, services.ConfigMgr.get_all):
        with pytest.raises(RuntimeError, match="configuration unavailable"):
            read()
    caplog.set_level(logging.INFO)
    private = "secret-fixture-opaque"
    source = {
        "admin": {"password": private},
        "multirag": {"host": "127.0.0.1", "secret_key": private},
        "postgresql": {"host": "db", "user": private, "password": private, "dbname": private},
        "redis": {"host": "localhost:6379", "db": 3, "password": private},
        "minio": {"host": "storage:9000", "user": private, "password": private},
    }
    monkeypatch.setattr(config, "read_config", lambda _: source)
    original = config.load_configurations("unused")
    config.SERVICE_CONFIGS.configs = original
    exported = services.ConfigMgr.get_all()
    assert [row["name"] for row in exported] == ["multirag_0", "postgresql", "redis", "minio"]
    assert exported[2]["extra"] == {"database": 3}
    assert private not in json.dumps(exported) + caplog.text + repr(original)
    assert all(set(item) <= {"id", "name", "host", "port", "service_type", "extra"} for item in exported)
    exported[2]["extra"].clear()
    assert services.ConfigMgr.get_all()[2]["extra"] == {"database": 3}

    def reload_and_read(i: int) -> list[str]:
        config.SERVICE_CONFIGS.configs = original if i % 2 else list(reversed(original))
        return [row["name"] for row in services.ConfigMgr.get_all()]

    names = [row["name"] for row in exported]
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(row in (names, names[::-1]) for row in pool.map(reload_and_read, range(40)))


def test_service_names_are_exact_and_probes_are_scoped(admin_services: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch) -> None:
    config, services = admin_services
    source = {"redis": {"host": "localhost:6379", "db": 0}, "nats": {"host": "queue", "port": 4222}}
    monkeypatch.setattr(config, "read_config", lambda _: source)
    one, two = config.load_configurations("unused")
    similar = one.model_copy(update={"name": "redis-2", "host": "user:private@db"})
    calls: list[str] = []

    def failed() -> None:
        calls.append("cache")
        raise OSError("private-DSN")

    monkeypatch.setattr(health_utils, "get_redis_info", failed)
    monkeypatch.setattr(health_utils, "get_nats_info", lambda *_: pytest.fail("unrelated service was probed"))
    for order in ([one, two, similar], [similar, two, one]):
        config.SERVICE_CONFIGS.configs = order
        detail = services.ServiceMgr.get_service_details("redis-2")
        assert detail["name"] == "redis-2" and detail["host"] == "-" and detail["status"] == "timeout"
        assert "private" not in json.dumps(detail) and detail["elapsed"].isdecimal()
        assert [row["name"] for row in services.ServiceMgr.get_services_by_type("cache")] == [v.name for v in order if v is not two]
    assert len(calls) == 6
    config.SERVICE_CONFIGS.configs = [one, one]
    for name, code in [("redis", 409), ("REDIS", 404), ("0", 404), ("redis/not-found", 404), ("redis-2", 404), ("redis%2F", 404)]:
        with pytest.raises(services.AdminException) as exc:
            services.ServiceMgr.get_service_details(name)
        assert exc.value.code == code
    assert len(calls) == 6
