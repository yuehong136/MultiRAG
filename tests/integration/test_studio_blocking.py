"""Rig, motion and provider receipts through the private project HTTP entry."""

import json
from typing import Any

import pytest
from sqlalchemy.orm import Session

from api.db.db_models import StudioJob
from api.db.services import studio_planner
from api.db.services.artwork_store import digest
from tests.support.creative_studio import Workbench, key, registered, wait
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration
Json = dict[str, Any]


def test_pose_version_and_pinned_take(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Workbench(image_http_api, monkeypatch)
    path = s.start()
    rev = s.data("GET", path)["revision"]
    model = registered(s, monkeypatch)
    shot, clip = key(), key()
    source = {
        "version": "performance/1",
        "rig": "lan/1",
        "frames": 72,
        "look": {"palette": "jade", "scarf": True, "armor": True, "height": 100, "shoulders": 100, "face": 100, "hair": 100},
        "set": "terrace",
        "prop": "left",
        "bind": {},
        "pins": ["wristL"],
        "tracks": {},
    }
    rev["document"].update(shots=[{"id": shot, "title": "Private title"}], clips=[{"id": clip, "shot_id": shot, "frames": 72, "performance": source}])
    base = s.save(path, rev)
    assert s.data("GET", path)["revision"]["document"]["clips"][0]["performance"] == source
    calls = []

    async def suggest(config: Json, content: Json, rules: str, schema: Any, name: str, limit: int) -> tuple[str, Json]:
        assert name == "studio_motion" and limit == studio_planner.MAX_OUTPUT
        assert content["language"] == "en" and "Private" not in str(content) and "wristL" not in str(content)
        calls.append(1)
        channel = "bendL" if len(calls) == 1 else "wristL"
        out = {"cues": [{"frame": 26, "control": channel, "ease": "hold", "value": 58}], "note": "Catch a star"}
        return json.dumps(out), {"input": 36, "output": 30, "tokens": 66}

    monkeypatch.setattr(studio_planner, "structured", suggest)
    headers = {"Idempotency-Key": key()}
    body = {
        "goal": "Raise the arm",
        "revision_id": base["id"],
        "model_id": model,
        "assets": [],
        "clip_id": clip,
        "language": "en",
        "confirm_one_call": True,
        "motion": {"source": source, "scope": "action"},
    }
    s.request("POST", path + "/plans", 422, headers=headers, json={**body, "clip_id": None})
    s.request("POST", path + "/plans", 422, headers=headers, json={**body, "confirm_one_call": False})
    first = s.data("POST", path + "/plans", 202, json=body, headers=headers)
    jobpath = path + "/jobs/" + first["id"]
    result = wait(s, jobpath)
    assert result["state"] == "complete" and result["tokens"] == 66 and not result["items"]
    assert result["motion"]["base"] == digest(source)
    assert result["motion"]["patch"]["tracks"] == {"bendL": [{"frame": 26, "ease": "hold", "value": 58}]}
    assert s.data("POST", path + "/plans", 202, json=body, headers=headers) == result
    s.request("POST", path + "/plans", 409, json={**body, "goal": "repeat"}, headers=headers)
    s.request("GET", jobpath, 404, actor="other")
    assert calls == [1] and s.data("GET", path)["revision"] == base
    with Session(s.env["engine"]) as db:
        row = db.get(StudioJob, first["id"])
        assert row and "Raise the arm" not in str(row.payload) and "test-only-secret" not in str(row.payload)

    second = s.data("POST", path + "/plans", 202, json=body, headers={"Idempotency-Key": key()})
    failed = wait(s, path + "/jobs/" + second["id"])
    assert failed["error"] == "invalid_proposal" and failed["motion"]["patch"] is None and failed["tokens"] == 66
    base["document"]["clips"][0]["performance"]["tracks"] = result["motion"]["patch"]["tracks"]
    updated = s.save(path, base)
    assert updated["document"]["clips"][0]["performance"]["tracks"]["bendL"][0]["value"] == 58
    s.request("POST", path + "/plans", 412, json=body, headers={"Idempotency-Key": key()})
    assert calls == [1, 1]


def test_motion_shelf_is_private_reversible_and_survives_reload(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Workbench(image_http_api, monkeypatch)
    path = s.start()
    rev = s.data("GET", path)["revision"]
    source = {
        "version": "performance/1",
        "rig": "second/5",
        "frames": 120,
        "look": {"palette": "jade", "scarf": True, "armor": True, "height": 100, "shoulders": 100, "face": 100, "hair": 100},
        "set": "terrace",
        "prop": "left",
        "bind": {},
        "pins": [],
        "tracks": {},
    }
    request = {"source": source, "preset": {"action": "cross", "lead": "R", "travel_cm": 64, "beat": 47, "facing": 8, "strength": 95, "accents": []}}
    route = path + "/performance/preview"
    s.request("POST", route, 404, actor="other", json=request)
    s.request("POST", route, 422, json={**request, "source": {**source, "pins": ["strideL"]}})
    take = s.data("POST", route, json=request)
    early = s.data("POST", route, json={**request, "preset": {**request["preset"], "arrive": 60}})
    assert max(early["contacts"]["floor"][side][-1]["start"] for side in "LR") == 59 and early["contacts"]["grasp"]["touch"] > 60
    assert s.request("POST", route, 422, json={**request, "preset": {**request["preset"], "arrive": 9}}).json()["detail"] == "stop_out_of_reach"
    assert s.data("GET", path)["revision"] == rev
    item = {"id": key(), "name": "Cross", "height": 100, **{k: take[k] for k in ("rig", "frames", "tracks", "contacts")}}
    rev["document"]["motions"] = [item]
    s.save(path, rev)
    saved = s.data("GET", path)["revision"]
    assert saved["document"]["motions"] == [item]
    result = s.data("POST", route, json={"source": {**source, "frames": 96}, "movement": item, "mirror": True})
    assert result["prop"] == "right" and result["contacts"]["floor"]["L"][-1]["end"] == 96
    saved["document"].pop("motions")
    s.save(path, saved, "Remove")
    assert "motions" not in s.data("GET", path)["revision"]["document"]
    frame = [0, 960, 0, 0, 1440, 0, 0, 1580, 0]
    for d in (1, -1):
        frame.extend([d * 210, 1390, 0, d * 239, 1120, 15, d * 239, 868, 64, d * 90, 900, 0, d * 97, 475, 28, d * 101, 60, 0, d * 101, 21, 135])
    body = {"source": source, "joints": {"version": "joints/1", "samples": [frame, frame]}}
    route = path + "/performance/retarget"
    s.request("POST", route, 404, actor="other", json=body)
    s.request("POST", route, 422, json={**body, "url": "https://invalid.example"})
    before = s.data("GET", path)["revision"]
    mapped = s.data("POST", route, json=body)
    assert mapped["ground"] == "detected" and mapped["draft"]["rig"] == "second/5"
    for kind in ("approach", "collect"):
        shot = s.data("POST", path + "/performance/preview", json={**request, "preset": {**request["preset"], "action": kind}})
        partner = s.data("POST", route, json={**body, "source": shot, "mirror": True, "alignment": "start"})
        if kind == "approach":
            assert partner["draft"]["tracks"]["depth"][0]["value"] == shot["tracks"]["depth"][0]["value"]
        assert partner["draft"]["contacts"]["grasp"] == shot["contacts"]["grasp"]
        assert partner["draft"]["prop"] == shot["prop"]
    local = {**body, "source": take, "region": "arm_l", "window": {"start": 0, "end": 100}, "keep": [{"start": 10, "end": 20}]}
    s.request("POST", route, 404, actor="other", json=local)
    s.request("POST", route, 422, json={**local, "region": "lower"})
    part = s.data("POST", route, json=local)
    assert part["ground"] == "omitted" and {"asked", "grip"} <= {k["why"] for k in part["kept"]}
    assert part["draft"]["tracks"] == take["tracks"] and part["draft"]["contacts"] == take["contacts"]
    grip = take["contacts"]["grasp"]
    empty = {**local, "window": {"start": grip["start"], "end": grip["end"]}, "keep": []}
    assert s.request("POST", route, 422, json=empty).json()["detail"] == "takeover_empty"
    assert before == s.data("GET", path)["revision"]
