"""Immutable branch history, conflicts, privacy and permission boundaries."""

from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db.db_models import StudioRevision
from tests.support.creative_studio import ROOT, Workbench, key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration


def test_private_cuts(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    studio = Workbench(image_http_api, monkeypatch)
    assert studio.data("GET", "/creative/capabilities")["planner"]
    assert not studio.data("GET", "/creative/capabilities", actor="normal")["enabled"]
    studio.request("GET", ROOT, 403, actor="normal")
    studio.request("GET", ROOT, 403, actor="api")
    body = {"title": "Pilot"}
    headers = {"Idempotency-Key": key()}
    created = studio.data("POST", ROOT, 201, json=body, headers=headers)
    path = ROOT + "/" + created["id"]
    assert path.endswith(studio.data("POST", ROOT, 201, json=body, headers=headers)["id"])
    studio.request("POST", ROOT, 409, json={"title": "no"}, headers=headers)
    assert len(studio.data("GET", ROOT)["items"]) == 1
    assert studio.data("GET", ROOT, actor="other")["items"] == []
    studio.request("GET", path, 404, actor="other")
    view = studio.data("GET", path)
    rev = view["revision"]
    assert rev["branch_id"] == created["branch_id"] and rev["impact"] == {}
    doc = rev["document"]
    branch = path + "/branches/" + rev["branch_id"]
    shot_id = key()
    doc["shots"] = [{"id": shot_id, "title": "Mountain"}]
    doc["clips"] = [{"id": key(), "shot_id": shot_id, "frames": 48}]
    edit = {"label": "Rough cut", "document": doc}
    match = {"If-Match": '"' + rev["id"] + '"'}
    studio.request("POST", branch + "/preview", 428, json=edit)
    studio.request("POST", branch + "/preview", 404, json=edit, headers=match, actor="other")
    invalid = studio.request("POST", branch + "/preview", 422, json={**edit, "private": "not-in-errors"}, headers=match)
    assert "not-in-errors" not in invalid.text
    plan = studio.data("POST", branch + "/preview", json=edit, headers=match)
    assert plan["dispatches"] == 0 and plan["impact"]["duration"] == 48
    assert studio.data("GET", path)["revision"]["document"]["clips"] == []
    safe = {**edit, "proof": plan["proof"]}
    studio.request("POST", branch + "/commits", 409, json={**safe, "label": "different"}, headers=match | headers)
    saved = studio.data("POST", branch + "/commits", 201, json=safe, headers=match | headers)
    assert studio.data("POST", branch + "/commits", 201, json=safe, headers=match | headers) == saved
    studio.request("POST", branch + "/commits", 412, json=safe, headers={**match, "Idempotency-Key": key()})
    fresh = studio.data("GET", path)
    assert fresh["revision"] == saved and len(fresh["history"]) == 2
    other = studio.start()
    fork = {"revision_id": saved["id"], "title": "Alternate"}
    studio.request("POST", other + "/branches", 404, json=fork, headers={"Idempotency-Key": key()})
    second = studio.data("POST", path + "/branches", 201, json=fork, headers={"Idempotency-Key": key()})
    alt = studio.data("GET", path, params={"branch_id": second["id"]})["revision"]
    assert alt["parent_id"] == saved["id"]
    alt["document"]["clips"][0]["frames"] = 72
    studio.save(path, alt)
    assert studio.data("POST", ROOT, 201, json=body, headers=headers)["branch_id"] == rev["branch_id"]
    tiles = studio.data("GET", ROOT)["items"]
    assert len(tiles) == 2 and tiles[0]["id"] == created["id"]
    branches = tiles[0]["branches"]
    assert [(b["id"], b["frames"], b["head"]) for b in branches] == [(second["id"], 72, 2), (rev["branch_id"], 48, 2)]
    assert [b["head_label"] for b in branches] == ["v2", "Rough cut"]
    assert all(b["cover_id"] is None and b["clips"] == 1 and "document" not in b for b in branches)
    assert studio.data("GET", ROOT, actor="other")["items"] == []
    assert saved["impact"] == plan["impact"]
    assert studio.data("GET", path, params={"branch_id": rev["branch_id"]})["revision"] == saved
    assert studio.data("GET", path + "/revisions/" + rev["id"])["document"]["clips"] == []
    with Session(studio.env["engine"]) as db:
        state = db.scalar(select(StudioRevision).where(StudioRevision.id == saved["id"]))
        assert state and state.document == saved["document"] and state.number == 2
        # A head created before the library index remains readable without any backfill.
        state.impact = saved["impact"]
        db.commit()
    assert studio.data("GET", ROOT)["items"] == tiles


def test_concurrent_adoption(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s = Workbench(image_http_api, monkeypatch)
    path = s.start()
    rev = s.data("GET", path)["revision"]
    dest = path + "/branches/" + rev["branch_id"]
    match = {"If-Match": '"' + rev["id"] + '"'}
    proposals = []
    for name in ["B", "C"]:
        edit = {"label": name, "document": rev["document"]}
        plan = s.data("POST", dest + "/preview", headers=match, json=edit)
        proposals.append({**edit, "proof": plan["proof"]})

    def submit(body: dict[str, Any]) -> int:
        return requests.post(
            s.env["base"] + "/api/v1" + dest + "/commits", headers={**match, "Idempotency-Key": key(), "Authorization": "Bearer " + s.env["tokens"]["owner"]}, json=body, timeout=15
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit, proposals)) == [201, 412]
    assert len(s.data("GET", path)["history"]) == 2
