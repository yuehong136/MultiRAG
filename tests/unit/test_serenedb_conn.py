from __future__ import annotations

import pytest
from psycopg.conninfo import conninfo_to_dict

from core.utils.serenedb_conn import _connection_info


@pytest.mark.parametrize("value", [" ", "postgresql://user:sample@/db", "postgresql://user:sample@host/db?host=other", "postgresql://user:sample@host"])
def test_invalid_serenedb_url_never_falls_back(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("SERENEDB_DSN", value)
    with pytest.raises(ValueError) as exc:
        _connection_info()
    assert "sample" not in str(exc.value)


def test_complete_url_precedes_selected_engine_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SERENEDB_DSN", "postgresql://special:a%27b%20c@server/db?sslmode=verify-full")
    fields = conninfo_to_dict(_connection_info())
    assert fields["user"] == "special"
    assert fields["password"] == "a'b c"
    assert fields["port"] == "7890" and fields["sslmode"] == "verify-full"
