"""Dataset lists count only the authorized page, in one optional SQL query."""

from typing import Any
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import Document, Knowledgebase
from tests.support.dataset_management_http import management_api as management_api
from tests.support.dataset_management_http import request_api, sql_state
from tests.support.resource_journal import ResourceJournal


def test_dataset_status_counts_and_visibility(management_api: dict[str, Any]) -> None:
    env = management_api
    first, empty, foreign = env["datasets"]
    owner, _, _ = env["users"]
    extra = [uuid4().hex for _ in range(4)]
    ResourceJournal("dataset-list-parsing").event("reserve-documents", ids=extra, dataset=first, database=env["engine"].url.database)
    env["documents"].extend(extra)
    with Session(env["engine"]) as db:
        db.get_one(Document, env["documents"][0]).run = "0"
        other = db.get_one(Document, env["documents"][1])
        other.kb_id, other.run = first, "1"
        db.get_one(Knowledgebase, foreign).permission = "team"
        for identifier, run in zip(extra, "2334", strict=True):
            db.add(Document(id=identifier, kb_id=first, created_by=owner, name="entry.txt", type="txt", parser_id="naive", run=run))
        db.commit()

    before = sql_state(env)
    assert not any(item["kb_id"] == empty for item in before[Document.__tablename__].values())
    expected = {"unstart_count": 1, "running_count": 1, "cancel_count": 1, "done_count": 2, "fail_count": 1}
    queries: list[dict[str, Any]] = []

    def capture(conn: sa.Connection, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool) -> None:
        if conn.engine.url.database == env["engine"].url.database and Document.__tablename__ in statement and "GROUP BY" in statement.upper():
            queries.append(parameters)

    def read(params: dict[str, Any], *, actor: int = 0) -> dict[str, Any]:
        queries.clear()
        response = request_api(env, "GET", "/datasets", credential=env["keys"][actor], params=params)
        assert response.status_code == 200
        data = response.json()
        assert data["code"] == 0
        return data

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", capture)
    try:
        for params in [{}, {"include_parsing_status": "false"}, {"include_parsing_status": 0}]:
            rows = read(params)["data"]
            assert not queries and {r["id"] for r in rows} == {first, empty}
            assert all(expected.keys().isdisjoint(row) and "parsing_status" not in row for row in rows)
        enabled = {"include_parsing_status": "true"}
        for actor in (0, 2):
            data = read(enabled, actor=actor)
            assert data["total_datasets"] == 2
            rows_by_id = {r["id"]: r for r in data["data"]}
            assert set(rows_by_id) == {first, empty}
            assert len(queries) == 1 and set(queries[0].values()) == {first, empty}
            assert {key: rows_by_id[first][key] for key in expected} == expected
            assert all(rows_by_id[empty][key] == 0 for key in expected)
            assert all("parsing_status" not in row for row in rows_by_id.values())
        page = read({**enabled, "page_size": 1})
        assert len(page["data"]) == 1 and len(queries) == 1 and list(queries[0].values()) == [page["data"][0]["id"]]
        assert read({**enabled, "page": 3, "page_size": 1})["data"] == [] and not queries
        assert read({**enabled, "id": first})["data"][0]["id"] == first and len(queries) == 1 and list(queries[0].values()) == [first]
        queries.clear()
        denied = request_api(env, "GET", "/datasets", credential=env["keys"][0], params={**enabled, "id": foreign})
        assert denied.json()["code"] == 102 and not queries
        assert request_api(env, "GET", "/datasets", params=enabled).status_code == 401 and not queries
        for invalid in ["", "maybe"]:
            assert request_api(env, "GET", "/datasets", credential=env["keys"][0], params={"include_parsing_status": invalid}).status_code == 422 and not queries
    finally:
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", capture)
    assert sql_state(env) == before
