from __future__ import annotations

import importlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


def test_service_name_grammar_and_transport(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "admin/client"))
    cli = importlib.import_module("multirag_cli")
    shell = cli.MultiRAGCLI()
    transport = Mock(login_token="admin-session")
    shell.multirag_client = cli.MultiRAGClient(transport, "admin")
    for op in ("SHOW", "START", "RESTART", "SHUTDOWN"):
        for arg in ("1", "'0'", "''", "'nats/1'", "'../admin'", "'bad name'", "'a%2Fb'", "'nats'; SHOW CURRENT", "'nats' extra"):
            assert shell.parse_command(f"{op} SERVICE {arg};")["type"] == "error"
    assert shell.parse_command("STARTUP SERVICE 'nats';")["type"] == "error"
    with pytest.raises(RuntimeError, match="not supported"):
        shell.execute_command(shell.parse_command("START SERVICE 'nats';"))
    transport.request.assert_not_called()
    for op, method in (("SHOW", "GET"), ("RESTART", "PUT"), ("SHUTDOWN", "DELETE")):
        transport.request.reset_mock()
        transport.request.return_value = SimpleNamespace(status_code=501)
        cmd = shell.parse_command(f"{op} SERVICE 'nats-2';")
        with pytest.raises(RuntimeError, match="HTTP 501"):
            shell.execute_command(cmd)
        transport.request.assert_called_once_with(method, "admin/services/nats-2", use_api_base=True, auth_kind="admin")

    data = {"type": "cache", "name": "redis", "status": "alive", "host": "localhost", "port": 6379, "elapsed": "2", "message": ""}
    for item in ({"service_name": "redis", "status": "alive", "extra": {"password": "private"}}, {**data, "name": "nats"}, {**data, "password": "private"}):
        transport.request.return_value = SimpleNamespace(status_code=200, json=lambda row=item: {"code": 0, "data": row})
        with pytest.raises(RuntimeError, match="service"):
            shell.execute_command(shell.parse_command("SHOW SERVICE 'redis';"))
    assert "private" not in capsys.readouterr().out
