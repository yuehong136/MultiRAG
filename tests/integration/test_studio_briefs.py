"""Test the paid review boundary with PostgreSQL and authenticated identities."""

import json
from typing import Any

import pytest
from sqlalchemy.orm import Session

from api.db.db_models import StudioJob
from api.db.services import studio_planner
from api.media.studio_protocol import StudioError
from common.app_config import get_app_config
from tests.integration.test_creative_jobs import registered, wait
from tests.integration.test_studio_reviews import add_cut, screen
from tests.support.creative_studio import key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources
from tests.support.studio_team import Team

pytestmark = pytest.mark.integration
Json = dict[str, Any]


def setup(env: Json, patch: pytest.MonkeyPatch) -> tuple[Team, str, Json]:
    s = Team(env, patch)
    add_cut(s)
    r = screen(s)
    s.admit("normal", "approver")
    model = registered(s, patch)
    opts = get_app_config().creative_studio
    patch.setattr(opts, "trial_models", {model: frozenset(["ideas"])})
    note = s.data("POST", r + "/notes", 201, headers=s.headers, json={"start": 1, "end": 8, "body": "Turn down the wind"})
    s.data("POST", r + "/notes", 201, headers=s.headers, json={"start": 9, "end": 10, "body": "Do not send this"})
    return s, r + "/briefs", {"serial": 3, "language": "en", "notes": [note["id"]], "model_id": model}


def test_only_selected_text_and_one_approved_call(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s, r, selection = setup(image_http_api, monkeypatch)
    received = []

    async def respond(config: Json, content: Json, *args: Any) -> tuple[str, Json]:
        received.append(content)
        return json.dumps({"items": [{"index": 1, "action": "Duck the wind.", "department": "sound", "check": "No clipping."}]}), {"input": 12, "output": 10, "tokens": 22, "cached": 0}

    monkeypatch.setattr(studio_planner, "structured", respond)
    s.request("GET", r, 403, actor="normal")
    s.request("POST", r + "/quote", 403, actor="normal", json=selection)
    s.request("POST", r + "/quote", 422, json={**selection, "notes": selection["notes"] * 2})
    s.request("POST", r + "/quote", 409, json={**selection, "notes": [key()]})
    s.request("POST", r + "/quote", 409, json={**selection, "serial": 2})
    q = s.data("POST", r + "/quote", json=selection)
    assert q["dispatches"] == 0 and not received and q["previous"] is None and "Turn down" not in str(q)
    body = {"selection": selection, "proof": q["proof"], "previous": None, "confirm_one_call": True}
    s.request("POST", r, 403, actor="normal", headers=s.headers, json=body)
    s.request("POST", r, 422, headers=s.headers, json={**body, "confirm_one_call": False})
    s.request("POST", r, 409, headers=s.headers, json={**body, "proof": "c" * 64})
    assert not received
    headers = s.headers
    job = s.data("POST", r, 202, headers=headers, json=body)
    assert wait(s, s.path + "/jobs/" + job["id"])["state"] == "complete"
    replay = s.data("POST", r, 202, headers=headers, json=body)
    assert replay["id"] == job["id"] and replay["tokens"] == 22 and replay["tasks"] == [{"action": "Duck the wind.", "note_id": selection["notes"][0], "department": "sound", "check": "No clipping."}]
    assert s.data("GET", r)["items"] == [replay]
    assert all(j["id"] != job["id"] for j in s.data("GET", s.path + "/jobs")["items"])
    s.request("POST", r, 409, headers=s.headers, json=body)
    q2 = s.data("POST", r + "/quote", json=selection)
    assert q2["previous"] == job["id"] and q2["proof"] != q["proof"]
    s.request("POST", r, 409, headers=s.headers, json={**body, "proof": q2["proof"]})
    assert received == [{"language": "en", "entries": [{"index": 1, "text": "Turn down the wind"}]}]
    with Session(image_http_api["engine"]) as db:
        row = db.get(StudioJob, job["id"])
        assert row and all(s not in str(row.payload) + str(row.result) for s in ("Turn down", "private direction", "Do not send", "test-only-secret"))


@pytest.mark.parametrize("failure", ["dispatch_unknown", "invalid_plan"])
def test_interrupted_and_malformed_are_never_resubmitted(image_http_api: Json, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    s, r, selection = setup(image_http_api, monkeypatch)
    calls = []

    async def fail(*args: Any) -> tuple[str, Json]:
        calls.append(1)
        if failure == "dispatch_unknown":
            raise StudioError(failure, 502)
        return '{"items":[]}', {"tokens": 33}

    monkeypatch.setattr(studio_planner, "structured", fail)
    q = s.data("POST", r + "/quote", json=selection)
    body = {"selection": selection, "proof": q["proof"], "previous": None, "confirm_one_call": True}
    headers = s.headers
    j = s.data("POST", r, 202, headers=headers, json=body)
    result = wait(s, s.path + "/jobs/" + j["id"])
    assert result["state"] == ("interrupted" if failure == "dispatch_unknown" else "failed")
    replay = s.data("POST", r, 202, headers=headers, json=body)
    assert not replay["tasks"] and replay["error"] == failure and replay["tokens"] == (33 if failure == "invalid_plan" else None)
    assert len(calls) == 1


def test_manual_list_is_a_new_private_snapshot_even_without_a_planner(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s, r, selection = setup(image_http_api, monkeypatch)
    monkeypatch.setattr(get_app_config().creative_studio, "planner", frozenset())
    entry = {"note_id": selection["notes"][0], "department": "sound", "action": "Lower the wind", "check": "No clipping"}
    body = {"parent_id": None, "tasks": [entry], "language": "en"}
    headers = s.headers
    s.request("POST", r + "/save", 403, actor="normal", headers=headers, json=body)
    s.request("POST", r + "/save", 409, headers=headers, json={**body, "tasks": [{**entry, "note_id": key()}]})
    s.request("POST", r + "/save", 409, headers=headers, json={**body, "parent_id": key()})
    note = s.data("POST", r + "/save", 201, headers=headers, json=body)
    assert s.data("POST", r + "/save", 201, headers=headers, json=body) == note
    assert note["model"] is None and note["tasks"] == [entry] and note["state"] == "complete" and note["tokens"] is None
    edit = s.data("POST", r + "/save", 201, headers=s.headers, json={**body, "parent_id": note["id"], "tasks": [{**entry, "action": "Crossfade"}]})
    assert edit["parent_id"] == note["id"] and edit["id"] != note["id"]
    assert s.data("GET", r)["items"] == [edit, note]
