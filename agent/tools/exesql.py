#
#  Copyright 2024 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#
import contextlib
import json
import os
import re
from abc import ABC
from importlib import import_module
from typing import Any

import pandas as pd
import psycopg2
import pymysql

from agent.tools.base import ToolBase, ToolMeta, ToolParamBase
from common.connection_utils import timeout
from common.exceptions import ToolError
from common.ssrf_guard import assert_host_is_safe

_SQL_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
_POSTGRES_DOLLAR = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")
_SQL_CHUNK_ID = re.compile(r"\[ID:[0-9]+\]")
_SQL_FENCE = re.compile(r"\A```(?:sql)?\s*(.*?)\s*```\Z", flags=re.IGNORECASE | re.DOTALL)
_READ_SQL = frozenset({"SELECT", "WITH", "SHOW", "DESCRIBE", "DESC", "EXPLAIN"})
_WRITE_SQL = frozenset(
    """
    INSERT UPDATE DELETE REPLACE MERGE TRUNCATE CREATE DROP ALTER RENAME GRANT REVOKE
    LOCK UNLOCK CALL EXEC EXECUTE COPY VACUUM ANALYZE SET RESET USE KILL LOAD CHECKPOINT
    BEGIN COMMIT ROLLBACK START SHUTDOWN INTO OUTFILE DUMPFILE FOR PRAGMA
    """.split()
)


def _invalid_sql() -> ToolError:
    return ToolError("ExeSQL accepts read-only queries only. Check every statement, quote and comment.", code="invalid_arguments")


def _quoted_sql_end(text: str, start: int, quote: str, *, backslash: bool = False) -> int:
    i = start + 1
    while i < len(text):
        if backslash and text[i] == "\\":
            i += 2
        elif text[i] != quote:
            i += 1
        elif text.startswith(quote * 2, i):
            i += 2
        else:
            return i + 1
    raise _invalid_sql()


def _sql_comment_end(text: str, start: int, *, nested: bool) -> int:
    depth = 1
    i = start + 2
    while i < len(text):
        if nested and text.startswith("/*", i):
            depth += 1
            i += 2
        elif text.startswith("*/", i):
            depth -= 1
            i += 2
            if depth == 0:
                return i
        else:
            i += 1
    raise _invalid_sql()


def _mask_sql_literals_and_comments(text: str, db_type: str) -> str:
    """Leave executable characters at their original offsets for validation and splitting."""
    mysql = db_type in {"mysql", "mariadb", "oceanbase"}
    postgres = db_type == "postgres"
    mssql = db_type == "mssql"
    masked = list(text)
    i = 0
    while i < len(text):
        ch = text[i]
        if (mysql and ch == "#") or (text.startswith("--", i) and (not mysql or i + 2 == len(text) or text[i + 2] <= " ")):
            end = i + 1
            while end < len(text) and text[end] not in "\r\n":
                end += 1
        elif text.startswith("/*", i):
            if mysql and text.startswith(("/*!", "/*M!"), i):
                raise _invalid_sql()
            end = _sql_comment_end(text, i, nested=postgres or mssql)
        elif ch in {"'", '"'} or (mysql and ch == "`"):
            pg_escape = postgres and ch == "'" and i > 0 and text[i - 1] in "Ee" and (i == 1 or not (text[i - 2].isalnum() or text[i - 2] in "_$"))
            end = _quoted_sql_end(text, i, ch, backslash=mysql or pg_escape)
        elif mssql and ch == "[":
            end = _quoted_sql_end(text, i, "]")
        elif postgres and ch == "$" and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] in "_$")) and (match := _POSTGRES_DOLLAR.match(text, i)):
            end = text.find(match.group(), match.end())
            if end == -1:
                raise _invalid_sql()
            end += len(match.group())
        else:
            i += 1
            continue
        masked[i:end] = " " * (end - i)
        i = end
    return "".join(masked)


def _validated_sql_statements(sql: str, db_type: str) -> list[str]:
    """Reject the entire batch before DNS resolution or opening any driver."""
    text = sql.strip()
    if fence := _SQL_FENCE.fullmatch(text):
        text = fence.group(1)
    masked = _mask_sql_literals_and_comments(text, db_type)
    # Remove citation markers only in executable text, preserving quoted data.
    markers = list(_SQL_CHUNK_ID.finditer(masked))
    if markers:
        cleaned = list(text)
        for marker in markers:
            cleaned[marker.start() : marker.end()] = " " * len(marker.group())
        text = "".join(cleaned)
        masked = _SQL_CHUNK_ID.sub(lambda m: " " * len(m.group()), masked)
    statements = []
    start = 0
    for boundary in re.finditer(r";|\Z", masked):
        fragment = masked[start : boundary.start()]
        if fragment.strip():
            words = [word.upper() for word in _SQL_WORD.findall(fragment)]
            if not words or words[0] not in _READ_SQL or not _WRITE_SQL.isdisjoint(words):
                raise _invalid_sql()
            statements.append(text[start : boundary.start()].strip())
        start = boundary.end()
    if not statements:
        raise _invalid_sql()
    return statements


class ExeSQLParam(ToolParamBase):
    """
    Define the ExeSQL component parameters.
    """

    def __init__(self) -> None:
        self.meta: ToolMeta = {
            "name": "execute_sql",
            "description": "Run read-only SQL queries on the configured database.",
            "parameters": {"sql": {"type": "string", "description": "Read-only SQL statements to execute.", "default": "{sys.query}", "required": True}},
        }
        super().__init__()
        self.db_type = "mysql"
        self.database = ""
        self.username = ""
        self.host = ""
        self.port = 3306
        self.password = ""
        self.max_records = 1024

    def check(self) -> None:
        self.check_valid_value(self.db_type, "Choose DB type", ["mysql", "postgres", "mariadb", "mssql", "IBM DB2", "trino", "oceanbase"])
        self.check_empty(self.database, "Database name")
        self.check_empty(self.username, "database username")
        self.check_empty(self.host, "IP Address")
        self.check_positive_integer(self.port, "IP Port")
        if self.port > 65535:
            raise ValueError("IP Port must be at most 65535.")
        if self.db_type != "trino":
            self.check_empty(self.password, "Database password")
        self.check_positive_integer(self.max_records, "Maximum number of records")
        if self.max_records > 10000:
            raise ValueError("Maximum number of records must be at most 10000.")
        if self.database == "rag_flow":
            if self.host == "ragflow-mysql":
                raise ValueError("For the security reason, it does not support database named rag_flow.")
            if self.password == "infini_rag_flow":
                raise ValueError("For the security reason, it does not support database named rag_flow.")

    def get_input_form(self) -> dict[str, dict]:
        return {"sql": {"name": "SQL", "type": "line"}}


class ExeSQL(ToolBase, ABC):
    component_name = "ExeSQL"

    @timeout(int(os.environ.get("COMPONENT_EXEC_TIMEOUT", 60)))
    def _invoke(self, **kwargs: Any) -> str | None:
        if self.check_if_canceled("ExeSQL processing"):
            return

        def convert_decimals(obj: Any) -> Any:
            import math
            from decimal import Decimal

            if isinstance(obj, float):
                # Handle NaN and Infinity which are not valid JSON values
                if math.isnan(obj) or math.isinf(obj):
                    return None
                return obj
            if isinstance(obj, Decimal):
                return float(obj)  # 或 str(obj)
            elif isinstance(obj, dict):
                return {k: convert_decimals(v) for k, v in obj.items()}
            elif isinstance(obj, list):
                return [convert_decimals(item) for item in obj]
            return obj

        for key, empty in (("json", []), ("formalized_content", "")):
            if key in self._param.outputs:
                self.set_output(key, empty)
        self._param.outputs.pop("_ERROR", None)
        sql = kwargs.get("sql", self._param.sql)
        if not isinstance(sql, str) or not sql.strip():
            raise ToolError("SQL for `ExeSQL` MUST not be empty.", code="invalid_arguments")

        if self.check_if_canceled("ExeSQL processing"):
            return

        # Canvas.get_input already resolved the node's saved template. A model
        # argument or a resolved value may itself contain braces as SQL data.
        if "sql" not in kwargs:
            values = self.get_input_elements_from_text(sql)
            args = {}
            for key, item in values.items():
                value = item["value"]
                if value is None:
                    raise ToolError("ExeSQL template contains an unresolved variable.", code="invalid_arguments")
                args[key] = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
            sql = self.string_format(sql, args)
        self.set_input_value("sql", sql)

        if self.check_if_canceled("ExeSQL processing"):
            return

        # The execution path must enforce the same public-host policy as the
        # connection probe. Dial the validated IP to prevent DNS rebinding.
        sqls = _validated_sql_statements(sql, self._param.db_type)
        safe_host = assert_host_is_safe(self._param.host)
        if self._param.db_type in ["mysql", "mariadb"]:
            db = pymysql.connect(
                db=self._param.database, user=self._param.username, host=safe_host, port=self._param.port, password=self._param.password, init_command="SET SESSION TRANSACTION READ ONLY"
            )
        elif self._param.db_type == "oceanbase":
            db = pymysql.connect(
                db=self._param.database,
                user=self._param.username,
                host=safe_host,
                port=self._param.port,
                password=self._param.password,
                charset="utf8mb4",
                init_command="SET SESSION TRANSACTION READ ONLY",
            )
        elif self._param.db_type == "postgres":
            db = psycopg2.connect(dbname=self._param.database, user=self._param.username, host=safe_host, port=self._param.port, password=self._param.password)
        elif self._param.db_type == "mssql":
            pyodbc = import_module("pyodbc")
            conn_str = (
                r"DRIVER={ODBC Driver 17 for SQL Server};"
                r"SERVER=" + safe_host + "," + str(self._param.port) + ";"
                r"DATABASE=" + self._param.database + ";"
                r"UID=" + self._param.username + ";"
                r"PWD=" + self._param.password
            )
            db = pyodbc.connect(conn_str, readonly=True)
        elif self._param.db_type == "trino":
            try:
                trino = import_module("trino")
                BasicAuthentication = import_module("trino.auth").BasicAuthentication
            except Exception:
                raise Exception("Missing dependency 'trino'. Please install: pip install trino")

            def _parse_catalog_schema(db: str) -> tuple[str | None, str | None]:
                if not db:
                    return None, None
                if "." in db:
                    c, s = db.split(".", 1)
                elif "/" in db:
                    c, s = db.split("/", 1)
                else:
                    c, s = db, "default"
                return c, s

            catalog, schema = _parse_catalog_schema(self._param.database)
            if not catalog:
                raise Exception("For Trino, `database` must be 'catalog.schema' or at least 'catalog'.")

            http_scheme = "https" if os.environ.get("TRINO_USE_TLS", "0") == "1" else "http"
            auth = None
            if http_scheme == "https" and self._param.password:
                auth = BasicAuthentication(self._param.username, self._param.password)

            try:
                db = trino.dbapi.connect(
                    host=safe_host, port=int(self._param.port or 8080), user=self._param.username or "ragflow", catalog=catalog, schema=schema or "default", http_scheme=http_scheme, auth=auth
                )
            except Exception as e:
                raise Exception("Database Connection Failed! \n" + str(e))
        elif self._param.db_type == "IBM DB2":
            ibm_db = import_module("ibm_db")

            conn_str = f"DATABASE={self._param.database};HOSTNAME={safe_host};PORT={self._param.port};PROTOCOL=TCPIP;UID={self._param.username};PWD={self._param.password};"
            try:
                conn = ibm_db.connect(conn_str, "", "")
                if conn is False or conn is None:
                    raise ConnectionError("DB2 connection was not established.")
            except Exception as e:
                raise Exception("Database Connection Failed! \n" + str(e))

            try:
                sql_res = []
                formalized_content = []
                for single_sql in sqls:
                    if self.check_if_canceled("ExeSQL processing"):
                        return

                    try:
                        stmt = ibm_db.exec_immediate(conn, single_sql)
                        rows = []
                        row = ibm_db.fetch_assoc(stmt)
                        while row and len(rows) < self._param.max_records:
                            if self.check_if_canceled("ExeSQL processing"):
                                return
                            rows.append(row)
                            row = ibm_db.fetch_assoc(stmt)

                        if not rows:
                            sql_res.append({"content": "No record in the database!"})
                            continue

                        df = pd.DataFrame(rows)
                        for col in df.columns:
                            if pd.api.types.is_datetime64_any_dtype(df[col]):
                                df[col] = df[col].dt.strftime("%Y-%m-%d")

                        df = df.where(pd.notnull(df), None)

                        sql_res.append(convert_decimals(df.to_dict(orient="records")))
                        formalized_content.append(df.to_markdown(index=False, floatfmt=".6f"))
                    except Exception as error:
                        # Recovery must succeed before another statement is attempted.
                        # A lost connection/failed rollback is a node failure.
                        if ibm_db.rollback(conn) is False:
                            raise ConnectionError("DB2 transaction recovery failed.") from error
                        message = f"SQL Execution Failed: {single_sql}\n{error}"
                        sql_res.append({"content": message})
                        formalized_content.append(message)
            finally:
                with contextlib.suppress(Exception):
                    ibm_db.close(conn)

            self.set_output("json", sql_res)
            self.set_output("formalized_content", "\n\n".join(formalized_content))
            return self.output("formalized_content")
        try:
            if self._param.db_type == "postgres":
                db.set_session(readonly=True)
            cursor = db.cursor()
        except Exception as e:
            with contextlib.suppress(Exception):
                db.close()
            raise Exception("Database Connection Failed! \n" + str(e))

        try:
            sql_res = []
            formalized_content = []
            for single_sql in sqls:
                if self.check_if_canceled("ExeSQL processing"):
                    return

                try:
                    cursor.execute(single_sql)
                    if cursor.rowcount == 0:
                        sql_res.append({"content": "No record in the database!"})
                        continue
                    rows = cursor.fetchmany(self._param.max_records)
                    if not rows:
                        sql_res.append({"content": "No record in the database!"})
                        continue
                    if self._param.db_type == "mssql":
                        single_res = pd.DataFrame.from_records(rows, columns=[desc[0] for desc in cursor.description])
                    else:
                        single_res = pd.DataFrame(list(rows))
                        single_res.columns = [i[0] for i in cursor.description]

                    for col in single_res.columns:
                        if pd.api.types.is_datetime64_any_dtype(single_res[col]):
                            single_res[col] = single_res[col].dt.strftime("%Y-%m-%d")

                    single_res = single_res.where(pd.notnull(single_res), None)

                    sql_res.append(convert_decimals(single_res.to_dict(orient="records")))
                    formalized_content.append(single_res.to_markdown(index=False, floatfmt=".6f"))
                except Exception as error:
                    # PostgreSQL rejects later statements until the failed transaction
                    # is rolled back. Never suppress a failed recovery/connection loss.
                    if self._param.db_type == "trino":
                        # Trino defaults to AUTOCOMMIT; rollback without an active
                        # transaction raises. Only server query failures may continue;
                        # transport/session failures are not statement results.
                        if not isinstance(error, trino.exceptions.TrinoQueryError):
                            raise
                        if db.transaction is not None:
                            db.rollback()
                    else:
                        db.rollback()
                    message = f"SQL Execution Failed: {single_sql}\n{error}"
                    sql_res.append({"content": message})
                    formalized_content.append(message)
        finally:
            with contextlib.suppress(Exception):
                cursor.close()
            with contextlib.suppress(Exception):
                db.close()

        self.set_output("json", sql_res)
        self.set_output("formalized_content", "\n\n".join(formalized_content))
        return self.output("formalized_content")

    def thoughts(self) -> str:
        return "Query sent—waiting for the data."
