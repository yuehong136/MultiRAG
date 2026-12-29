"""Document-engine selection is independent from metadata credentials."""

from typing import Any

import pytest

from common import app_config, settings


@pytest.fixture
def sections(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    for name in ("DSN", "HOST", "PORT", "PASSWORD", "USER", "DBNAME", "SSLMODE"):
        monkeypatch.delenv(f"SERENEDB_{name}", raising=False)
    values: dict[str, Any] = {"postgresql": {"host": "main", "dbname": "business", "port": 5432}}
    monkeypatch.setattr(app_config, "read_config", lambda _: values)
    monkeypatch.setattr(settings, "get_app_config", app_config.load_app_config)
    return values


def test_serenedb_selected_explicitly(sections: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DOC_ENGINE", raising=False)
    sections["serenedb"] = {"host": "search", "password": "private-demo", "db_name": "docs"}
    assert not settings.DOC_ENGINE_SERENEDB and settings.SERENEDB == {}
    monkeypatch.setenv("DOC_ENGINE", "SereneDB")
    assert settings.DOC_ENGINE_SERENEDB
    assert settings.SERENEDB == {"host": "search", "port": 7890, "user": "postgres", "sslmode": "disable", "password": "private-demo", "db_name": "docs"}
    monkeypatch.setenv("SERENEDB_PORT", "7892")
    monkeypatch.setenv("SERENEDB_DBNAME", "corpus")
    monkeypatch.setenv("SERENEDB_PASSWORD", "overridden")
    cfg = app_config.load_app_config()
    assert cfg.postgresql.dbname == "business"
    assert cfg.serenedb.port == 7892 and cfg.serenedb.password == "overridden"
    assert settings.SERENEDB["db_name"] == "corpus"
    assert sections["serenedb"]["password"] == "private-demo"
    assert "overridden" not in repr(cfg.serenedb)
    monkeypatch.setenv("SERENEDB_DSN", "postgresql://example.invalid/selected")
    monkeypatch.setenv("SERENEDB_PORT", "invalid")
    assert app_config.load_app_config().serenedb == app_config.SereneDBConfig()
    assert settings.SERENEDB == {}


@pytest.mark.parametrize(("key", "value"), [("PORT", "0"), ("PORT", "65536"), ("PORT", "private-port"), ("SSLMODE", "private-mode"), ("HOST", "  ")])
def test_serenedb_invalid_config(sections: dict[str, Any], monkeypatch: pytest.MonkeyPatch, key: str, value: str) -> None:
    monkeypatch.setenv("DOC_ENGINE", "serenedb")
    monkeypatch.setenv(f"SERENEDB_{key}", value)
    sections["serenedb"] = {"password": "private-password"}
    with pytest.raises(app_config.AppConfigError, match="serenedb") as exc:
        app_config.load_app_config()
    assert "private-" not in str(exc.value)
    assert exc.value.__context__ is None
