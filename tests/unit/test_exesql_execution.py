"""Statement recovery, cancellation and driver lifecycle at explicit IO seams."""

import asyncio
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from agent.canvas import Canvas
from agent.tools import exesql
from agent.tools.exesql import ExeSQL, ExeSQLParam
from common.exceptions import ToolError
from tests.support.resource_journal import ResourceJournal


class SQLTool(ExeSQL):
    def __init__(self, db_type: str = "postgres") -> None:
        self._param = ExeSQLParam()
        self._param.db_type = db_type
        self._param.host = "8.8.8.8"
        self.executed: list[str] = []
        self.cancelled = False

    def check_if_canceled(self, message: str = "") -> bool:
        return self.cancelled

    def get_input_elements_from_text(self, txt: str) -> dict[str, dict[str, Any]]:
        return {}


@pytest.fixture(autouse=True)
def case_journal(request: pytest.FixtureRequest) -> Iterator[ResourceJournal]:
    journal = ResourceJournal(request.node.nodeid)
    journal.event("boundaries", external_services=False, driver="explicit test doubles")
    yield journal
    journal.event("case-complete", external_resources_created=False)


class Cursor:
    description = [("value",)]
    rowcount = 1

    def __init__(self, tool: SQLTool) -> None:
        self.tool = tool
        self.closed = False
        self.rows: list[tuple[int]] = []

    def execute(self, sql: str) -> None:
        self.tool.executed.append(sql)
        if sql == "SELECT bad":
            raise ValueError("statement error")
        if sql == "SELECT cancel":
            self.tool.cancelled = True
        self.rows = [] if sql == "SELECT empty" else [(1,)]
        self.rowcount = len(self.rows)

    def fetchmany(self, size: int) -> list[tuple[int]]:
        return self.rows[:size]

    def close(self) -> None:
        self.closed = True


class Connection:
    def __init__(self, tool: SQLTool) -> None:
        self.statement_cursor = Cursor(tool)
        self.rollbacks = 0
        self.closed = False

    def set_session(self, *, readonly: bool) -> None:
        assert readonly is True

    def cursor(self) -> Cursor:
        return self.statement_cursor

    def rollback(self) -> None:
        self.rollbacks += 1

    def close(self) -> None:
        self.closed = True


def attach(monkeypatch: pytest.MonkeyPatch, tool: SQLTool) -> Connection:
    connection = Connection(tool)
    monkeypatch.setattr(exesql.psycopg2, "connect", lambda **kwargs: connection)
    return connection


def test_statement_error_and_empty_result_keep_surrounding_results(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = SQLTool()
    assert tool.get_input_form() == {"sql": {"name": "SQL", "type": "line"}}
    connection = attach(monkeypatch, tool)
    tool._invoke(sql="SELECT first;SELECT bad;SELECT empty;SELECT last")
    results = tool.output("json")
    assert tool.executed == ["SELECT first", "SELECT bad", "SELECT empty", "SELECT last"]
    assert results[0] == results[3] == [{"value": 1}]
    assert "SQL Execution Failed: SELECT bad\nstatement error" == results[1]["content"]
    assert results[2] == {"content": "No record in the database!"}
    assert connection.rollbacks == 1 and connection.closed and connection.statement_cursor.closed


def test_rollback_failure_is_node_failure_and_closes_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = SQLTool()
    connection = attach(monkeypatch, tool)

    def broken() -> None:
        raise ConnectionError("connection lost")

    monkeypatch.setattr(connection, "rollback", broken)
    with pytest.raises(ConnectionError, match="connection lost"):
        tool._invoke(sql="SELECT first;SELECT bad;SELECT last")
    assert tool.executed == ["SELECT first", "SELECT bad"]
    assert connection.closed and connection.statement_cursor.closed


def test_connection_failure_is_not_a_statement_result(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = SQLTool()

    def broken(**kwargs: Any) -> None:
        raise ConnectionError("cannot connect")

    monkeypatch.setattr(exesql.psycopg2, "connect", broken)
    with pytest.raises(ConnectionError, match="cannot connect"):
        tool._invoke(sql="SELECT first;SELECT last")
    assert tool.executed == [] and tool.output("json") == ""


def test_cancellation_and_write_refusal_preserve_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = SQLTool()
    connection = attach(monkeypatch, tool)
    with pytest.raises(ToolError, match="read-only"):
        tool._invoke(sql="INSERT x;update x;DELETE x;SELECT cancel;SELECT last")
    assert not tool.executed
    assert tool._invoke(sql="SELECT cancel;SELECT last") is None
    assert tool.executed == ["SELECT cancel"]
    assert connection.closed and connection.statement_cursor.closed


@pytest.mark.parametrize("host", ["127.0.0.1", "169.254.169.254", "10.0.0.1", ""])
def test_unsafe_host_rejected_before_connect(monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    tool = SQLTool()
    tool._param.host = host

    def forbidden(**kwargs: Any) -> None:
        pytest.fail("unsafe host opened a connection")

    monkeypatch.setattr(exesql.psycopg2, "connect", forbidden)
    with pytest.raises(ValueError):
        tool._invoke(sql="SELECT first")


@pytest.mark.parametrize("cancel", [False, True])
def test_db2_statement_fetch_error_recovery_and_cancellation(monkeypatch: pytest.MonkeyPatch, cancel: bool) -> None:
    tool = SQLTool("IBM DB2")
    state: dict[str, Any] = {"rollbacks": 0, "closed": False, "fetches": 0}

    def execute(conn: object, sql: str) -> str:
        tool.executed.append(sql)
        state["fetches"] = 0
        if sql == "SELECT bad":
            raise ValueError("statement error")
        return sql

    def fetch(stmt: str) -> dict[str, int] | bool:
        state["fetches"] += 1
        if stmt == "SELECT fetchbad":
            raise ValueError("fetch error")
        if cancel:
            tool.cancelled = True
        return {"value": 1} if state["fetches"] == 1 else False

    def rollback(conn: object) -> None:
        state["rollbacks"] += 1

    driver = SimpleNamespace(connect=lambda *args: object(), exec_immediate=execute, fetch_assoc=fetch, rollback=rollback, close=lambda conn: state.update(closed=True))
    monkeypatch.setattr(exesql, "import_module", lambda name: driver)
    with pytest.raises(ToolError, match="read-only"):
        tool._invoke(sql="INSERT x;SELECT first;SELECT bad;SELECT fetchbad;SELECT last")
    assert not tool.executed
    tool._invoke(sql="SELECT first;SELECT bad;SELECT fetchbad;SELECT last")
    assert state["closed"]
    if cancel:
        assert tool.executed == ["SELECT first"] and state["rollbacks"] == 0
    else:
        assert tool.executed == ["SELECT first", "SELECT bad", "SELECT fetchbad", "SELECT last"]
        assert state["rollbacks"] == 2
        assert tool.output("json")[0] == tool.output("json")[-1] == [{"value": 1}]


@pytest.mark.parametrize("failure", ["connect", "rollback"])
def test_db2_connection_and_recovery_failures_are_not_statement_results(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    tool = SQLTool("IBM DB2")
    state = {"closed": False}

    def execute(conn: object, sql: str) -> None:
        tool.executed.append(sql)
        raise ValueError("statement error")

    driver = SimpleNamespace(connect=lambda *args: False if failure == "connect" else object(), exec_immediate=execute, rollback=lambda conn: False, close=lambda conn: state.update(closed=True))
    monkeypatch.setattr(exesql, "import_module", lambda name: driver)
    with pytest.raises(Exception, match=r"Connection Failed|recovery failed"):
        tool._invoke(sql="SELECT bad;SELECT last")
    assert tool.executed == ([] if failure == "connect" else ["SELECT bad"])
    assert state["closed"] is (failure == "rollback")


@pytest.mark.parametrize("state", ["autocommit", "transaction", "transport", "rollback-failure"])
def test_trino_recovery_uses_real_transaction_semantics(monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    class QueryError(Exception):
        pass

    tool = SQLTool("trino")
    tool._param.database = "catalog.schema"
    connection = Connection(tool)
    connection.transaction = object() if state in {"transaction", "rollback-failure"} else None
    real_execute = connection.statement_cursor.execute

    def execute(sql: str) -> None:
        if sql == "SELECT bad":
            tool.executed.append(sql)
            if state == "transport":
                raise ConnectionError("transport lost")
            raise QueryError("server rejected query")
        real_execute(sql)

    def rollback() -> None:
        if connection.transaction is None:
            raise RuntimeError("no transaction was started")
        if state == "rollback-failure":
            raise ConnectionError("transaction recovery failed")
        connection.rollbacks += 1
        connection.transaction = None

    monkeypatch.setattr(connection.statement_cursor, "execute", execute)
    monkeypatch.setattr(connection, "rollback", rollback)
    driver = SimpleNamespace(dbapi=SimpleNamespace(connect=lambda **kwargs: connection), exceptions=SimpleNamespace(TrinoQueryError=QueryError))
    monkeypatch.setattr(exesql, "import_module", lambda name: driver if name == "trino" else SimpleNamespace(BasicAuthentication=object))
    if state in {"transport", "rollback-failure"}:
        with pytest.raises(ConnectionError):
            tool._invoke(sql="SELECT first;SELECT bad;SELECT last")
        assert tool.executed == ["SELECT first", "SELECT bad"]
    else:
        tool._invoke(sql="SELECT first;SELECT bad;SELECT last")
        assert tool.output("json")[0] == tool.output("json")[2] == [{"value": 1}]
        assert "server rejected query" in tool.output("json")[1]["content"]
        assert connection.rollbacks == (1 if state == "transaction" else 0)
    assert connection.closed and connection.statement_cursor.closed


def test_unknown_rowcount_empty_fetch_keeps_later_statements(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = SQLTool()
    connection = attach(monkeypatch, tool)
    original = connection.statement_cursor.execute

    def execute(sql: str) -> None:
        original(sql)
        connection.statement_cursor.rowcount = -1

    monkeypatch.setattr(connection.statement_cursor, "execute", execute)
    tool._invoke(sql="SELECT first;SELECT empty;SELECT last")
    assert tool.output("json") == [[{"value": 1}], {"content": "No record in the database!"}, [{"value": 1}]]
    assert connection.rollbacks == 0 and connection.closed


@pytest.mark.parametrize("engine", ["mysql", "mariadb", "oceanbase", "postgres"])
def test_database_driver_receives_only_validated_address(monkeypatch: pytest.MonkeyPatch, engine: str) -> None:
    import socket

    tool = SQLTool(engine)
    tool._param.host = "db.invalid"
    looked_up: list[str] = []
    connected: list[str] = []

    def resolve(host: str, *args: Any, **kwargs: Any) -> list[Any]:
        looked_up.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 0))]

    def connect(**kwargs: Any) -> Connection:
        connected.append(kwargs["host"])
        return Connection(tool)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(exesql.psycopg2 if engine == "postgres" else exesql.pymysql, "connect", connect)
    tool._invoke(sql="SELECT first")
    assert looked_up == ["db.invalid"]
    assert connected == ["8.8.8.8"] and tool.executed == ["SELECT first"]


@pytest.mark.parametrize(
    ("engine", "statement"),
    [
        ("mysql", "SELECT 'hello; world' AS note"),
        ("mysql", "SELECT 'it\\'; is intact'"),
        ("mariadb", "SELECT 1 # comment; DELETE\n"),
        ("oceanbase", "SELECT 'DROP; UPDATE' AS note"),
        ("postgres", "SELECT 'it''s; intact'"),
        ("postgres", "SELECT E'it\\'; is intact'"),
        ("postgres", 'SELECT "column;name" FROM t'),
        ("postgres", "SELECT $$hello; world$$"),
        ("postgres", "SELECT $body$hello; world$body$"),
        ("postgres", "SELECT 1 /* ignored; /* nested */ DROP */"),
        ("mssql", "SELECT [column;name] FROM t"),
        ("mssql", "SELECT [an]]other;name] FROM t"),
        ("trino", "SELECT 1 -- comment; DELETE\n"),
        ("IBM DB2", "WITH a AS (SELECT 'DELETE; UPDATE' AS note) SELECT * FROM a"),
    ],
)
def test_sql_dialect_keeps_quoted_and_commented_semicolons(engine: str, statement: str) -> None:
    assert exesql._validated_sql_statements(statement + "; SELECT 2", engine) == [statement.strip(), "SELECT 2"]


@pytest.mark.parametrize(
    ("engine", "statement"),
    [
        ("postgres", "SELECT 1; DELETE FROM t"),
        ("postgres", "WITH gone AS (DELETE FROM t RETURNING *) SELECT * FROM gone"),
        ("postgres", "SELECT 'not closed"),
        ("postgres", "SELECT 1 /* not closed"),
        ("postgres", "SELECT $body$missing; delimiter"),
        ("postgres", "EXPLAIN ANALYZE DELETE FROM t"),
        ("mysql", "SELECT 1 INTO OUTFILE 'x'"),
        ("mysql", "SELECT 1 /*! write */"),
        ("mariadb", "SELECT 1 /*M! write */"),
        ("mysql", "SELECT 1; SET autocommit=1"),
        ("mssql", "SELECT [unterminated"),
        ("mssql", "SELECT 1; EXEC procedure"),
        ("IBM DB2", "SELECT 1; INSERT INTO t VALUES (1)"),
        ("trino", "SELECT 1; CREATE TABLE t (col int)"),
        ("trino", "-- comment only"),
    ],
)
def test_unreadable_sql_is_rejected_before_host_resolution(monkeypatch: pytest.MonkeyPatch, engine: str, statement: str) -> None:
    tool = SQLTool(engine)
    tool.set_output("json", [{"old": 1}])
    tool.set_output("formalized_content", "old")
    monkeypatch.setattr(exesql, "assert_host_is_safe", lambda host: pytest.fail("invalid batch resolved the host"))
    with pytest.raises(ToolError, match="read-only") as failed:
        tool._invoke(sql=statement)
    assert failed.value.code == "invalid_arguments"
    assert tool.executed == [] and not tool.output("json") and not tool.output("formalized_content")


def test_saved_sql_templates_and_restricted_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = SQLTool()
    tool._param.sql = "SELECT '{writer@content}' AS note"
    assert list(tool.get_meta()["function"]["parameters"]["properties"]) == ["sql"]
    monkeypatch.setattr(tool, "get_input_elements_from_text", lambda text: {"writer@content": {"value": "left;right"}})
    attach(monkeypatch, tool)
    tool._invoke()
    assert tool.executed == ["SELECT 'left;right' AS note"]
    attach(monkeypatch, tool)
    tool._invoke(sql="SELECT '[ID:123]' AS note [ID:24]")
    assert tool.executed[-1] == "SELECT '[ID:123]' AS note"


@pytest.mark.parametrize(("key", "value"), [("port", 65536), ("max_records", 10001), ("max_records", True), ("max_records", 1.2)])
def test_exesql_rejects_invalid_connection_bounds(key: str, value: Any) -> None:
    config = ExeSQLParam()
    config.host, config.database, config.username, config.password = "db.example.org", "test", "user", "test"
    setattr(config, key, value)
    with pytest.raises(ValueError):
        config.check()


@pytest.mark.parametrize("template", ["{sys.query}", "{begin@statement}", "{{ sys.query }}", "{{ begin@statement }}"])
def test_exesql_canvas_resolves_saved_templates_only_once(monkeypatch: pytest.MonkeyPatch, template: str) -> None:
    monkeypatch.setattr(Canvas, "is_canceled", lambda self: False)
    params = {"db_type": "postgres", "host": "8.8.8.8", "database": "test", "username": "reader", "password": "test", "sql": template}
    components = {
        "begin": {"obj": {"component_name": "Begin", "params": {}}, "upstream": [], "downstream": ["ExeSQL:reader"]},
        "ExeSQL:reader": {"obj": {"component_name": "ExeSQL", "params": params}, "upstream": ["begin"], "downstream": []},
    }
    runtime = Canvas(json.dumps({"components": components, "path": [], "history": [], "retrieval": []}), tenant_id="owner")
    recorder = SQLTool()
    try:
        node = runtime.get_component_obj("ExeSQL:reader")
        original = "SELECT '{env.literal}' AS value"
        runtime.globals["sys.query"] = original
        runtime.globals["env.literal"] = "must not expand"
        runtime.get_component_obj("begin").set_output("statement", original)
        attach(monkeypatch, recorder)
        asyncio.run(node.invoke_async(**node.get_input()))
        assert recorder.executed == [original]
        assert not node.output("_ERROR")
        assert list(node.get_input_values()) == ["sql"]
        assert node.output("json") == [[{"value": 1}]]
    finally:
        runtime._thread_pool.shutdown(wait=True)
