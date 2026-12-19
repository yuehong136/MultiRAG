"""Regression tests for the service log files, access stream and dynamic levels."""

import gzip
import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.middleware.request_context import AccessLogMiddleware
from common import app_config, log_utils
from tests.unit.test_log_file_encoding import _isolated_loggers


@pytest.mark.parametrize("compress", [True, False])
def test_log_rotation_and_expiry(tmp_path: Path, compress: bool) -> None:
    old = tmp_path / "probe.log.1"
    old.write_text("expired")
    os.utime(old, (0, 0))
    active = tmp_path / "probe.log"
    handler = log_utils._RotatingLog(str(active), size=1, backups=2, age=1, compress=compress)
    try:
        assert not old.exists()
        assert handler.maxBytes == 1024 * 1024 and handler.backupCount == 2
        for i in range(4):
            handler.handle(logging.LogRecord("probe", logging.INFO, __file__, 0, f"{i} " + "a" * 600_000, (), None))
        assert active.read_text().startswith("3 ")
        for i in [1, 2]:
            backup = tmp_path / (f"probe.log.{i}" + (".gz" if compress else ""))
            data = gzip.decompress(backup.read_bytes()) if compress else backup.read_bytes()
            assert data.startswith(f"{3 - i} ".encode())
        assert len(list(tmp_path.glob("probe.log.*"))) == 2
    finally:
        handler.close()


def test_mixed_backup_retention(tmp_path: Path) -> None:
    for index, suffix in enumerate([".1", ".2.gz", ".1.gz"], start=1):
        path = tmp_path / ("probe.log" + suffix)
        path.touch()
        os.utime(path, (path.stat().st_mtime + index,) * 2)
    with closing(log_utils._RotatingLog(str(tmp_path / "probe.log"), size=1, backups=2, age=1, compress=False)):
        assert {path.name for path in tmp_path.glob("probe.log.*")} == {"probe.log.2.gz", "probe.log.1.gz"}


@pytest.mark.parametrize("fmt", ["plain", "json"])
def test_init_retries_and_masks_exception(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fmt: str) -> None:
    monkeypatch.setattr(log_utils, "initialized_root_logger", False)
    monkeypatch.setattr(log_utils, "pkg_levels", {})
    monkeypatch.setattr(log_utils, "get_project_base_directory", lambda: str(tmp_path))
    monkeypatch.setattr(logging, "captureWarnings", lambda capture: None)
    monkeypatch.setenv("LOG_LEVELS", "root=INFO,b777l=ERROR")
    config = app_config.AppConfig(observability=app_config.ObservabilityConfig(log_format=fmt))
    monkeypatch.setattr(app_config, "get_app_config", lambda: config)
    assert config.log.compress and (config.log.max_size, config.log.max_backups, config.log.max_age) == (100, 10, 30)

    with _isolated_loggers("", "sqlalchemy", "pdfminer", "b777l"):
        blocked = tmp_path / "logs"
        blocked.touch()
        before = logging.getLogger().handlers.copy()
        with pytest.raises(OSError):
            log_utils.init_root_logger("probe")
        assert logging.getLogger().handlers == before and not log_utils.initialized_root_logger
        blocked.unlink()
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(log_utils.init_root_logger, ["probe"] * 12))
        assert len(logging.getLogger().handlers) == 2
        logger = logging.getLogger("b777l")
        logger.info("before-change")
        assert log_utils.set_log_level("b777l", "debug")
        assert not log_utils.set_log_level("b777l", "invalid")
        assert log_utils.get_log_levels()["b777l"] == "DEBUG"
        logger.debug("after-change")
        try:
            raise ValueError("https://user:private-user@local.invalid/tokens/private-path?code=private-query")
        except ValueError:
            logger.exception("Authorization: bearer private-auth")
        logger.error("%d", "private-bad-format")
    content = (tmp_path / "logs/probe.log").read_text()
    assert "before-change" not in content and content.count("after-change") == 1
    assert "private-" not in content and "<log formatting failed>" in content
    assert "ValueError" in content
    assert re.search(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+00:00", content)
    if fmt == "json":
        assert all(json.loads(line)["ts"] for line in content.splitlines())


def test_http_access_severity_and_sensitive_fields(caplog: pytest.LogCaptureFixture) -> None:
    app = FastAPI()
    app.add_middleware(AccessLogMiddleware)

    @app.get("/tokens/{token}")
    async def get_token(token: str) -> str:
        if token.endswith("error"):
            raise ValueError(token)
        return "ok"

    caplog.set_level(logging.INFO, logger="multirag.access")
    with TestClient(app, raise_server_exceptions=False) as client:
        for path, status in (("/tokens/private-ok", 200), ("/private-unknown", 404), ("/tokens/private-error", 500)):
            assert client.get(path + "?state=private-query", headers={"Authorization": "Bearer private-auth"}).status_code == status
    records = [r for r in caplog.records if r.name == "multirag.access"]
    assert [r.levelno for r in records] == [logging.INFO, logging.WARNING, logging.ERROR]
    assert "path=/tokens/{token}" in records[0].getMessage()
    assert "path=<unmatched>" in records[1].getMessage()
    for record in records:
        assert "private-" not in record.getMessage()
        assert "has_query=True query_len=19" in record.getMessage()


def test_system_log_level_authentication_and_readback(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from api.utils.api_utils import async_current_user

    monkeypatch.setattr(log_utils, "pkg_levels", {})
    path = "/api/v1/system/config/log"
    with _isolated_loggers("b777l"):
        with monkeypatch.context() as unauthed:
            unauthed.delitem(client.app.dependency_overrides, async_current_user)
            assert client.put(path, json={"pkg_name": "b777l", "level": "DEBUG"}).status_code == 401
            assert client.get(path).status_code == 401
            assert log_utils.get_log_levels() == {}
        role = AsyncMock(return_value=False)
        monkeypatch.setattr(AsyncSession, "scalar", role)
        assert client.put(path, json={"pkg_name": "b777l", "level": "DEBUG"}).status_code == 403
        assert client.get(path).status_code == 403
        assert log_utils.get_log_levels() == {}
        role.return_value = True
        assert client.put(path, json={"pkg_name": "b777l", "level": "DEBUG"}).json()["retcode"] == 0
        assert client.put(path, json={"pkg_name": "b777l", "level": "invalid"}).json()["retcode"] != 0
        assert client.get(path).json()["data"] == {"b777l": "DEBUG"}
        assert logging.getLogger("b777l").isEnabledFor(logging.DEBUG)


def test_startup_logging_omits_arbitrary_config_values(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from common import config_utils

    monkeypatch.setattr(config_utils, "CONFIGS", {"nested": [{"unknown": "private-value"}], "untyped": "private-text"})
    with caplog.at_level(logging.INFO):
        config_utils.show_configs()
    assert "Loaded 2 configuration sections" in caplog.text
    assert "private-" not in caplog.text


def test_admin_errors_do_not_log_request_details(caplog: pytest.LogCaptureFixture) -> None:
    from fastapi import HTTPException

    from api.common.exceptions import AdminException, setup_exception_handlers

    app = FastAPI()
    setup_exception_handlers(app)

    @app.get("/test/{case}")
    async def fail(case: int) -> None:
        if case == 1:
            raise AdminException("private-admin")
        if case == 2:
            raise HTTPException(403, "private-http")
        raise ValueError("private-uncaught")

    with TestClient(app, raise_server_exceptions=False) as client:
        for case, code in [("1", 400), ("2", 403), ("3", 500), ("private-path", 400)]:
            assert client.get("/test/" + case).json()["code"] == code
    records = [r.getMessage() for r in caplog.records if r.name == "root"]
    assert len(records) == 4
    assert "private-" not in "".join(records)
