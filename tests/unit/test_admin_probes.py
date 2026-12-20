"""Admin CLI probes never use private credentials or versioned API prefixes."""

import importlib
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests


def test_cli_admin_probes_and_plan_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "admin/client"))
    cli = importlib.import_module("multirag_cli")
    client = cli.HttpClient(host="localhost", port=8130, api_key="private", verify_ssl=True)
    client.login_token = "private"
    assert client.build_url("admin/users") == "https://localhost:8130/api/v1/admin/users"
    assert client.build_url("datasets", use_api_base=False) == "https://localhost:8130/v1/datasets"
    shell = cli.MultiRAGCLI()
    shell.multirag_client = cli.MultiRAGClient(client, "admin")
    get = Mock(return_value=Mock(status_code=200, json=lambda: {"code": 0, "data": {"status": "ok"}}))
    monkeypatch.setattr(requests.Session, "get", get)
    for command, relative in (("live;", "live"), ("HEALTH;", "healthz")):
        shell.execute_command(shell.parse_command(command))
        assert get.call_args.args == (f"https://localhost:8130/{relative}",)
        assert "Authorization" not in get.call_args.kwargs["headers"]
    for quota in ("101", "-1", "2.5"):
        with pytest.raises(ValueError, match="Parse error"):
            shell.execute_command(shell.parse_command(f"SHOW USERS PLAN QUOTA {quota};"))
    client.login_token = None
    with pytest.raises(RuntimeError, match="requires an admin login"):
        shell.execute_command(shell.parse_command("SHOW USERS PLAN SUMMARY;"))
    shell.multirag_client = cli.MultiRAGClient(client, "user")
    with pytest.raises(RuntimeError, match="ADMIN mode"):
        shell.execute_command(shell.parse_command("HEALTH;"))
    assert get.call_count == 2
