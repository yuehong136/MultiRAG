"""Admin variable parsing and fail-closed CLI acknowledgements."""

import importlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from lark import Lark


@pytest.fixture
def cli_modules(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any]:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "admin/client"))
    return importlib.import_module("parser"), importlib.import_module("multirag_client")


@pytest.mark.parametrize(
    ("text", "expected"),
    [("0", "0"), ("false", "false"), ("-1", "-1"), ('"local host"', "local host"), ("''", ""), ("'{\"enabled\":false}'", '{"enabled":false}'), ("\"'edge'\"", "'edge'")],
)
def test_variable_parser_preserves_value(cli_modules: tuple[Any, Any], text: str, expected: str) -> None:
    parser_module, module = cli_modules
    parser = Lark(parser_module.GRAMMAR, start="start", parser="lalr", transformer=parser_module.MultiRAGCLITransformer())
    command = parser.parse(f"SET VAR mail.value {text};").children[0]
    assert module._variable_text(command["var_value"]) == expected
    calls: list[dict[str, Any]] = []

    def request(*args: Any, **kwargs: Any) -> SimpleNamespace:
        calls.append(kwargs)
        return SimpleNamespace(status_code=200, json=lambda: {"code": 0, "message": "Set variable successfully"})

    client = object.__new__(module.MultiRAGClient)
    client.server_type = "admin"
    client.http_client = SimpleNamespace(request=request)
    module.run_command(client, command)
    assert calls[0]["json_body"] == {"var_name": "mail.value", "var_value": expected}


@pytest.mark.parametrize("body", [{}, {"code": False}, {"code": "0"}, {"code": 400}, {"code": 0, "retcode": 1}])
def test_variable_cli_rejects_unacknowledged_result(cli_modules: tuple[Any, Any], body: dict[str, Any]) -> None:
    _, module = cli_modules
    with pytest.raises(RuntimeError):
        module._variable_response(SimpleNamespace(status_code=200, json=lambda: body))


def test_variable_cli_mode_and_encoded_get_path(cli_modules: tuple[Any, Any]) -> None:
    _, module = cli_modules
    client = object.__new__(module.MultiRAGClient)
    client.server_type = "user"
    with pytest.raises(RuntimeError, match="ADMIN"):
        client.set_variable({"var_name": "mail.server", "var_value": ""})
    calls: list[dict[str, Any]] = []

    def request(method: str, path: str, **kwargs: Any) -> SimpleNamespace:
        calls.append({"method": method, "path": path, **kwargs})
        return SimpleNamespace(status_code=200, json=lambda: {"code": 0, "data": []})

    client.server_type = "admin"
    client.http_client = SimpleNamespace(request=request)
    client._print_table_simple = lambda rows: None
    client.show_variable({"var_name": "mail"})
    assert calls == [{"method": "GET", "path": "admin/variables/bWFpbA%3D%3D", "use_api_base": True, "auth_kind": "admin"}]


@pytest.mark.parametrize("data", [None, "invalid", {}, [False], ["invalid"]])
def test_variable_cli_rejects_malformed_rows(cli_modules: tuple[Any, Any], data: Any) -> None:
    _, module = cli_modules
    with pytest.raises(RuntimeError, match="Invalid variable list"):
        module._variable_rows(SimpleNamespace(status_code=200, json=lambda: {"code": 0, "data": data}))


def test_admin_token_stats_parser_and_dispatch(cli_modules: tuple[Any, Any], capsys: pytest.CaptureFixture[str]) -> None:
    parser_module, module = cli_modules
    parser = Lark(parser_module.GRAMMAR, start="start", parser="lalr", transformer=parser_module.MultiRAGCLITransformer())
    client = object.__new__(module.MultiRAGClient)
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def request(method: str, path: str, **kwargs: Any) -> SimpleNamespace:
        calls.append((method, path, kwargs))
        row = {"tokens": 9007199254740993}
        return SimpleNamespace(status_code=200, json=lambda: {"code": 0, "data": row if path.endswith("summary") else [row]})

    client.http_client = SimpleNamespace(request=request)
    for text, path, params in [
        ("STATS USER 'a+b &c@example.invalid';", "", {"user_name": "a+b &c@example.invalid", "granularity": "HOUR"}),
        ("stats user 'u' from '2024-02-01 01:02:03' to '2024-02-29' month;", "", {"user_name": "u", "granularity": "MONTH", "from": "2024-02-01 01:02:03", "to": "2024-02-29"}),
        ("STATS USERS;", "/users", {"top": 10}),
        ("STATS USERS TOP 7 TO '2025-02-27';", "/users", {"top": 7, "to": "2025-02-27"}),
        ("STATS SUMMARY;", "/summary", {}),
    ]:
        command = parser.parse(text).children[0]
        for mode, token in [("user", "active"), ("admin", "")]:
            client.server_type = mode
            client.http_client.login_token = token
            with pytest.raises(RuntimeError, match="admin login"):
                module.run_command(client, command)
        assert not calls
        client.http_client.login_token = "active"
        module.run_command(client, command)
        assert calls.pop() == ("GET", "admin/stats/token" + path, {"auth_kind": "admin", "params": params})
        assert "9007199254740993" in capsys.readouterr().out


def test_admin_token_stats_rejects_invalid_input(cli_modules: tuple[Any, Any]) -> None:
    from lark.exceptions import LarkError

    parser_module, _ = cli_modules
    parser = Lark(parser_module.GRAMMAR, start="start", parser="lalr", transformer=parser_module.MultiRAGCLITransformer())
    for text in (
        "STATS USER;",
        "STATS USER '  ';",
        "STATS USER 'u' WEEK;",
        "STATS USERS TOP -1;",
        "STATS USERS TOP 0;",
        "STATS USERS TOP 1.1;",
        "STATS SUMMARY DAY;",
        "STATS SUMMARY FROM '2024-01-02' TO '2024-01-01';",
        "STATS SUMMARY TO '2025-02-29';",
        "STATS USERS; LIST USERS;",
        "STATS USERS",
    ):
        with pytest.raises((ValueError, LarkError)):
            parser.parse(text)


@pytest.mark.parametrize("payload", [{"code": 0, "data": None}, {"code": False, "data": []}, {"code": 0, "data": [{"error": "private user not supported"}]}, {"code": 400, "message": "private user"}])
def test_token_stats_cli_rejects_invalid_response(cli_modules: tuple[Any, Any], payload: dict[str, Any]) -> None:
    _, module = cli_modules
    client = object.__new__(module.MultiRAGClient)
    client.server_type = "admin"
    client.http_client = SimpleNamespace(login_token="active", request=lambda *args, **kwargs: SimpleNamespace(status_code=200, json=lambda: payload))
    with pytest.raises(RuntimeError) as exc:
        module.run_command(client, {"type": "stats_users", "top": 3})
    assert "private user" not in str(exc.value)


def test_admin_operation_logs_and_session_boundaries(cli_modules: tuple[Any, Any], capsys: pytest.CaptureFixture[str]) -> None:
    from lark.exceptions import LarkError

    parser_module, module = cli_modules
    parser = Lark(parser_module.GRAMMAR, start="start", parser="lalr", transformer=parser_module.MultiRAGCLITransformer())
    client = object.__new__(module.MultiRAGClient)
    calls: list[tuple[str, str, dict[str, Any]]] = []

    def request(method: str, path: str, **kwargs: Any) -> SimpleNamespace:
        calls.append((method, path, kwargs))
        return SimpleNamespace(status_code=200, json=lambda: {"code": 0, "data": [{"operation": "logout", "duration_ms": 9007199254740993}]})

    client.http_client = SimpleNamespace(request=request)
    for text, days in [("LIST USER 'a+b &c@example.invalid' LOGS;", 7), ("list user 'a+b &c@example.invalid' logs 30;", 30)]:
        command = parser.parse(text).children[0]
        for mode, token in [("user", "active"), ("admin", "")]:
            client.server_type = mode
            client.http_client.login_token = token
            with pytest.raises(RuntimeError, match="admin login"):
                module.run_command(client, command)
        assert not calls
        client.http_client.login_token = "active"
        module.run_command(client, command)
        assert calls.pop() == ("GET", "admin/logs", {"auth_kind": "admin", "params": {"user_name": "a+b &c@example.invalid", "days": days}})
        assert "9007199254740993" in capsys.readouterr().out
    for text in (
        "LIST USER '  ' LOGS;",
        "LIST USER u LOGS;",
        "LIST USER 'u' LOGS 0;",
        "LIST USER 'u' LOGS -1;",
        "LIST USER 'u' LOGS 1.5;",
        "LIST USER 'u' LOGS 9223372036854775808;",
        "LIST USER 'u' LOGS; LIST USERS;",
    ):
        with pytest.raises((ValueError, LarkError)):
            parser.parse(text)
    for payload in ({"code": 0, "data": None}, {"code": 0, "data": [{}]}, {"code": 0, "data": [{"error": "private user not supported"}]}, {"code": 400, "message": "private user"}):
        client.http_client.request = lambda *args, data=payload, **kwargs: SimpleNamespace(status_code=200, json=lambda: data)
        with pytest.raises(RuntimeError) as exc:
            module.run_command(client, command)
        assert "private user" not in str(exc.value)
