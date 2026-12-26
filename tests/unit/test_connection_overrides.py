"""The engine, Redis and every other connection use the address typed config reports.

``api.db.db_models`` builds its engines and ``core.utils.redis_conn`` its client
when they are imported, so each case starts a fresh process. The process may not
open a connection, and its configuration only names a closed local port.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]

SECTIONS: dict[str, Any] = {
    "postgresql": {"name": "postgresql", "dbname": "file_db", "user": "file", "password": "file-pg", "host": "127.0.0.1", "port": 1, "max_connections": 1, "stale_timeout": 1},
    "redis": {"db": 14, "username": "", "password": "file-redis", "host": "127.0.0.1:1"},
    "minio": {"user": "file", "password": "file-minio", "host": "127.0.0.1:1", "region": "", "bucket": "", "prefix_path": ""},
    "mysql": {"host": "file", "port": 1, "user": "file", "password": "file"},
    "opendal": {"scheme": "fs", "config": {"root": "file"}},
    "tcadp_config": {"secret_id": "file"},
}
OVERRIDES = {
    "MULTIRAG_POSTGRESQL__DBNAME": "env_db",
    "MULTIRAG_POSTGRESQL__PORT": "2",
    "MULTIRAG_POSTGRESQL__PASSWORD": "env-pg",
    "MULTIRAG_REDIS__DB": "15",
    "MULTIRAG_REDIS__HOST": "127.0.0.1:2",
    "MULTIRAG_REDIS__PASSWORD": "env-redis",
    "MULTIRAG_MINIO__PASSWORD": "env-minio",
    "MULTIRAG_MYSQL__HOST": "env",
    "MULTIRAG_OPENDAL__CONFIG__ROOT": "env",
    "MULTIRAG_TCADP_CONFIG__SECRET_ID": "env",
}
FROM_FILES = {"database": ["file_db", 1, "file-pg"], "redis": ["127.0.0.1", 1, 14, "file-redis"], "minio": "file-minio", "other": ["file", "file", "file"]}
FROM_ENVIRONMENT = {"database": ["env_db", 2, "env-pg"], "redis": ["127.0.0.1", 2, 15, "env-redis"], "minio": "env-minio", "other": ["env", "env", "env"]}

READ = """
import json, socket, sys, types

def forbidden(self, address):
    raise AssertionError("importing a client must not open a connection")

socket.socket.connect = forbidden

def opened(key, value):
    assert value.startswith("sealed:"), "decrypted twice, or never encrypted"
    return value.removeprefix("sealed:")

sys.modules["sealing"] = types.SimpleNamespace(opened=opened)

from api.db import db_models
from common import settings
from common.app_config import get_app_config
from common.config_utils import get_base_config
from core.utils.opendal_conn import get_opendal_config
from core.utils.redis_conn import REDIS_CONN

sys.path.insert(0, "admin/server")
from config import load_configurations

typed = get_app_config()
client = REDIS_CONN.REDIS.connection_pool.connection_kwargs
host, _, port = typed.redis.host.rpartition(":")
listed = {item.name: item for item in load_configurations("service_conf.yaml")}
print("RESULT" + json.dumps({
    "database": {
        "typed": [typed.postgresql.dbname, typed.postgresql.port, typed.postgresql.password],
        "engine": [db_models.engine.url.database, db_models.engine.url.port, db_models.engine.url.password],
        "async_engine": [db_models.async_engine.url.database, db_models.async_engine.url.port, db_models.async_engine.url.password],
        "admin_list": [listed["postgresql"].dbname, listed["postgresql"].port],
    },
    "redis": {
        "typed": [host, int(port), typed.redis.db, typed.redis.password],
        "client": [client["host"], client["port"], client["db"], client["password"]],
        "admin_list": [listed["redis"].host, listed["redis"].port, listed["redis"].database],
    },
    "minio": settings.MINIO["password"],
    "other": [get_base_config("mysql")["host"], get_opendal_config()["root"], get_base_config("tcadp_config")["secret_id"]],
}))
"""


def _run(tmp_path: Path, sections: dict[str, Any], overrides: dict[str, str]) -> subprocess.CompletedProcess[str]:
    overlay = tmp_path / "overlay.json"
    overlay.write_text(json.dumps(sections), encoding="utf-8")
    overlay.chmod(0o600)
    inherited = {name: value for name, value in os.environ.items() if not name.startswith("MULTIRAG_") and name not in {"DB_TYPE", "MINIO_HOST", "STORAGE_IMPL"}}
    return subprocess.run(
        [sys.executable, "-c", READ],
        cwd=ROOT,
        env={**inherited, **overrides, "MULTIRAG_CONFIG_OVERLAY_FILE": str(overlay), "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )


def _sealed(value: str) -> str:
    return "sealed:" + value


@pytest.mark.parametrize(("overrides", "expected"), [({}, FROM_FILES), (OVERRIDES, FROM_ENVIRONMENT)], ids=["files", "environment"])
@pytest.mark.parametrize("encrypted", [False, True], ids=["plain", "encrypted"])
def test_every_connection_agrees_with_typed_config(tmp_path: Path, overrides: dict[str, str], expected: dict[str, Any], encrypted: bool) -> None:
    sections = SECTIONS
    if encrypted:
        # A variable replaces the value of the file, so it holds what the file would hold: the ciphertext.
        sections = {name: {**section, "password": _sealed(section["password"])} if name in {"postgresql", "redis", "minio"} else section for name, section in SECTIONS.items()}
        sections |= {"encrypt_password": True, "encrypt_module": "sealing#opened", "private_key": "unused"}
        overrides = {name: _sealed(value) if name.endswith("PASSWORD") else value for name, value in overrides.items()}

    result = _run(tmp_path, sections, overrides)

    assert result.returncode == 0, result.stderr[-3000:]
    seen = json.loads(result.stdout.partition("RESULT")[2])
    database, redis = expected["database"], expected["redis"]
    assert seen["database"] == {"typed": database, "engine": database, "async_engine": database, "admin_list": database[:2]}
    assert seen["redis"] == {"typed": redis, "client": redis, "admin_list": redis[:3]}
    assert (seen["minio"], seen["other"]) == (expected["minio"], expected["other"])


@pytest.mark.parametrize("name", ["", "  ", "''", "null"])
def test_a_blank_database_name_never_selects_the_default_database(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    from common import config_utils

    monkeypatch.setenv("MULTIRAG_POSTGRESQL__DBNAME", name)

    with pytest.raises(ValueError, match="MULTIRAG_POSTGRESQL__DBNAME must name a database"):
        config_utils.read_config()


def test_overrides_only_apply_to_the_service_configuration(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from common import config_utils

    (tmp_path / "configs").mkdir()
    (tmp_path / "configs" / "other.yaml").write_text("redis: {db: 1}\n", encoding="utf-8")
    monkeypatch.setattr(config_utils, "get_project_base_directory", lambda: str(tmp_path))
    monkeypatch.setenv("MULTIRAG_REDIS__DB", "3")

    assert config_utils.read_config("other.yaml") == {"redis": {"db": 1}}


def test_a_child_with_its_own_overlay_does_not_inherit_overrides_of_it(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.support.overlay_environment import without_overrides

    monkeypatch.setenv("MULTIRAG_POSTGRESQL__DBNAME", "live")
    monkeypatch.setenv("MULTIRAG_MILVUS__HOSTS", "http://kept.invalid")
    monkeypatch.setenv("MINIO_HOST", "storage")

    child = without_overrides({"postgresql": {}, "minio": {}})

    assert child["MULTIRAG_MILVUS__HOSTS"] == "http://kept.invalid"
    assert not {"MULTIRAG_POSTGRESQL__DBNAME", "MINIO_HOST"} & child.keys()
    assert "MINIO_HOST" in without_overrides(["postgresql"])
