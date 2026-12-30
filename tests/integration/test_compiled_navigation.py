"""Navigation deletes through the authenticated route, independent SQL and Milvus readback."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import pytest
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import Task, UserTenant
from core.advanced_rag.knowlege_compile.dataset_nav import search_dataset_nav
from core.utils.compilation_index import CompilationIndex
from tests.support.compiled_navigation import compiled_navigation as compiled_navigation
from tests.support.compiled_navigation import navigation_parts, publish_navigation, published_navigation
from tests.support.dataset_search_http import request
from tests.support.dataset_search_http import search_api as search_api
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api

Data = dict[str, Any]


def _snapshot(env: Data) -> Data:
    response = request(env, "GET", "/navigation")
    assert response.status_code == 200 and response.headers["Cache-Control"] == "private, no-store"
    return response.json()["data"]


def _walk(env: Data, snapshot: Data) -> list[Data]:
    items = list(snapshot["items"])
    seen: set[str] = set()
    for node in items:
        assert node["id"] not in seen
        seen.add(node["id"])
        if not node["has_children"]:
            continue
        result = request(env, "GET", f"/navigation/{quote(node['name'], safe='')}/children")
        assert result.status_code == 200
        content = result.json()["data"]
        assert content["revision"] == snapshot["revision"] and content["total"] == len(content["items"])
        assert all(child["parent_kwd"] == node["name"] for child in content["items"])
        items.extend(content["items"])
    return items


def _doc_ids(env: Data, snapshot: Data) -> list[str]:
    return [item["doc_id"] for item in _walk(env, snapshot) if item["type"] == "doc"]


def _visible(env: Data) -> list[Data]:
    rows = published_navigation(env)
    assert navigation_parts(env) == {part for row in rows for part in row["parts"]}
    assert not published_navigation(env, "nav_retired")
    return rows


def test_navigation_leaf_branch_clear_and_ownership(compiled_navigation: Data) -> None:
    env = compiled_navigation
    root, branch, a, b, sibling, c = env["tree"]
    initial = _snapshot(env)
    assert not {"clusters", "documents", "doc_ids_kwd", "md_with_weight", "doc_count_int"} & initial.keys()
    assert initial["can_delete"] and initial["doc_count"] == 3
    assert initial["total"] == 1 and initial["items"][0]["name"] == root["name"]
    assert initial["items"][0]["doc_count"] == 3 and initial["items"][0]["has_children"]
    route = f"/navigation/{branch['name']}/children"
    kids = request(env, "GET", route, params={"keywords": "  pear "})
    assert kids.status_code == 200 and kids.headers["Cache-Control"] == "private, no-store"
    data = kids.json()["data"]
    assert data["revision"] == initial["revision"] and data["total"] == 1
    assert data["items"][0]["doc_id"] == b["doc_id"] and not data["items"][0]["has_children"]
    search = request(env, "GET", "/navigation", params={"keywords": "PEAR"}).json()["data"]
    assert search["total"] == 1 and len(search["items"]) == 3 and search["doc_count"] == 3
    assert {item["id"] for item in search["items"] if not item.get("matched")} == {root["id"], branch["id"]}
    assert {hit["match_kind"] for hit in search["items"] if hit.get("matched")} == {"doc"}
    assert [hit["doc_id"] for hit in search["items"] if hit.get("matched")] == [b["doc_id"]]
    assert request(env, "GET", route, token="invalid").status_code in (401, 403)
    assert request({**env, "dataset": env["foreign"]}, "GET", route).status_code == 404
    for retired in ("/nav", "/nav/navc_one/children", "/navigation/unknown/children"):
        assert request(env, "GET", retired).status_code == 404
    assert {doc["id"] for doc in _walk(env, initial) if doc["name"] == "doc.txt"} == {a["id"], b["id"]}
    tenant = env["owners"][0]
    route = "/navigation/" + a["id"]
    params = {"revision": initial["revision"]}
    assert request(env, "DELETE", route, params=params, token="invalid").status_code in (401, 403)
    assert request({**env, "dataset": env["foreign"]}, "DELETE", "/navigation", params=params).status_code == 404
    assert request(env, "DELETE", "/navigation").status_code in (400, 422)
    assert request(env, "DELETE", "/navigation/" + branch["name"], params=params).status_code == 404

    task = uuid4().hex
    membership = update(UserTenant).where(UserTenant.user_id == tenant, UserTenant.tenant_id == tenant)
    try:
        with env["engine"].begin() as db:
            db.execute(membership.values(role="normal"))
        assert not _snapshot(env)["can_delete"]
        for endpoint in (route, "/navigation"):
            assert request(env, "DELETE", endpoint, params=params).status_code == 404
        with env["engine"].begin() as db:
            db.execute(membership.values(role="owner"))
            db.execute(Task.__table__.insert().values(id=task, task_type="parse", doc_id=c["doc_id"], progress=0.2))
        for endpoint in (route, "/navigation"):
            assert request(env, "DELETE", endpoint, params=params).status_code == 409
    finally:
        with env["engine"].begin() as db:
            db.execute(membership.values(role="owner"))
            db.execute(delete(Task).where(Task.id == task))
    assert len(_visible(env)) == 6
    assert request(env, "DELETE", route, params=params).json()["data"] == {"deleted": 1}
    current = _snapshot(env)
    assert current["doc_count"] == 2 and current["revision"] != initial["revision"]
    remaining = _visible(env)
    assert len(remaining) == 5 and not search_dataset_nav(env["index"], remaining, "Apple")
    assert search_dataset_nav(env["index"], remaining, "Pear")
    stored = {doc["id"]: doc for doc in env["index"].read(remaining)}
    assert stored[branch["id"]]["q_768_vec"] == b["q_768_vec"]
    assert stored[root["id"]]["q_768_vec"][0] == 0
    assert "Apple" not in str(stored)
    assert request(env, "DELETE", "/navigation", params=params).status_code == 409
    assert request(env, "DELETE", "/navigation/" + branch["id"], params={"revision": current["revision"]}).json()["data"] == {"deleted": 2}
    assert {r["id"] for r in _visible(env)} == {sibling["id"], c["id"], root["id"]}
    last = _snapshot(env)
    assert _doc_ids(env, last) == [c["doc_id"]]
    assert all(record["doc_ids_kwd"] == [c["doc_id"]] for record in env["index"].read(_visible(env)) if record["id"] != c["id"])
    assert request(env, "DELETE", "/navigation", params={"revision": last["revision"]}).json()["data"] == {"deleted": 3}
    empty = _snapshot(env)
    assert not _visible(env) and empty["items"] == [] and empty["doc_count"] == 0


def test_navigation_failed_commit_and_cleanup_retry_preserves_new_publication(compiled_navigation: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    env = compiled_navigation
    params = {"revision": _snapshot(env)["revision"]}
    branch = "/navigation/" + env["tree"][1]["id"]
    initial = navigation_parts(env)

    async def fail_commit(db: AsyncSession) -> None:
        await db.flush()
        raise RuntimeError("injected SQL failure")

    def fail_write(*args: Any) -> None:
        raise RuntimeError("injected staging failure")

    for target, method, stub in [(AsyncSession, "commit", fail_commit), (CompilationIndex, "_verify", fail_write)]:
        with monkeypatch.context() as patch:
            patch.setattr(target, method, stub)
            response = request(env, "DELETE", branch, params=params)
            assert response.status_code == 503 and "injected" not in response.text
        assert len(_visible(env)) == 6 and navigation_parts(env) == initial
    with monkeypatch.context() as patch:
        patch.setattr(CompilationIndex, "remove", lambda *_: None)
        assert request(env, "DELETE", "/navigation", params=params).status_code == 503
    assert not published_navigation(env) and navigation_parts(env) == initial
    (receipt,) = published_navigation(env, "nav_retired")
    assert set(receipt["parts"]) == initial
    new = publish_navigation(env)
    assert request(env, "DELETE", "/navigation", params=params).json()["data"] == {"deleted": 0}
    assert len(_visible(env)) == 6 and navigation_parts(env) == {key for row in new for key in row["parts"]}
    assert request(env, "DELETE", "/navigation", params=params).status_code == 409
    assert _snapshot(env)["doc_count"] == 3


def test_navigation_concurrent_read_and_mutually_exclusive_confirmations(compiled_navigation: Data, monkeypatch: pytest.MonkeyPatch) -> None:
    env = compiled_navigation
    params = {"revision": _snapshot(env)["revision"]}
    read = CompilationIndex.read
    reading = Event()
    resume = Event()

    def delay(index: CompilationIndex, rows: list[Data]) -> list[Data]:
        if not reading.is_set():
            reading.set()
            assert resume.wait(20)
        return read(index, rows)

    with monkeypatch.context() as patch, ThreadPoolExecutor(3) as pool:
        patch.setattr(CompilationIndex, "read", delay)
        fetch = pool.submit(request, env, "GET", "/navigation")
        try:
            assert reading.wait(10)
            removals = [pool.submit(request, env, "DELETE", "/navigation/" + env["tree"][i]["id"], params=params) for i in (2, 3)]
            assert sorted(f.result(timeout=15).status_code for f in removals) == [200, 409]
        finally:
            resume.set()
        assert fetch.result(timeout=10).status_code == 409
    assert len(_visible(env)) == 5 and _snapshot(env)["doc_count"] == 2


def test_legacy_keyword_arrays_preserve_branch_identity_and_revision(compiled_navigation: Data) -> None:
    env = compiled_navigation
    initial = _snapshot(env)
    assert request(env, "DELETE", "/navigation", params={"revision": initial["revision"]}).status_code == 200
    root, branch, _, _, sibling, other = env["tree"]
    for row in env["tree"]:
        row["type_kwd"] = [row["type_kwd"]]
    sibling["type_kwd"] = []
    other.pop("type_kwd")
    publish_navigation(env)
    legacy = _snapshot(env)
    assert legacy["revision"] != initial["revision"]
    assert {item["id"] for item in _walk(env, legacy) if item["type"] == "cluster"} == {root["id"], branch["id"], sibling["id"]}
    assert len(_doc_ids(env, legacy)) == 3
    assert search_dataset_nav(env["index"], _visible(env), "Pear")
    route = "/navigation/" + branch["id"]
    assert request(env, "DELETE", route, params={"revision": initial["revision"]}).status_code == 409
    assert request(env, "DELETE", route, params={"revision": legacy["revision"]}).json()["data"] == {"deleted": 3}
    assert {r["id"] for r in _visible(env)} == {root["id"], sibling["id"], other["id"]}
    assert _doc_ids(env, _snapshot(env)) == [other["doc_id"]]


def test_navigation_deleting_last_leaf_removes_only_empty_ancestors(compiled_navigation: Data) -> None:
    env = compiled_navigation
    root, branch, a, b, sibling, c = env["tree"]
    for target, count, survivors in [(sibling, 2, [root, branch, a, b]), (a, 1, [root, branch, b]), (b, 3, [])]:
        revision = _snapshot(env)["revision"]
        response = request(env, "DELETE", "/navigation/" + target["id"], params={"revision": revision})
        assert response.status_code == 200 and response.json()["data"] == {"deleted": count}
        remaining = _visible(env)
        assert {row["id"] for row in remaining} == {row["id"] for row in survivors}
        if remaining:
            actual = {row["id"]: row for row in env["index"].read(remaining)}
            for cluster in (root, branch):
                assert set(actual[cluster["id"]]["doc_ids_kwd"]) == {row["doc_id"] for row in survivors[2:]}
            assert search_dataset_nav(env["index"], remaining, "Pear")
            assert not search_dataset_nav(env["index"], remaining, "Atlantic")
            assert c["doc_id"] not in _doc_ids(env, _snapshot(env))
    assert _snapshot(env)["doc_count"] == 0 and not navigation_parts(env)
