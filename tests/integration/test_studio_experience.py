"""Verify an actual rendered take, another project, version comparison and the portable archive."""

import json
from hashlib import sha256
from io import BytesIO
from typing import Any
from zipfile import ZipFile

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from api.db.db_models import StudioAsset, StudioShoot, StudioSkill
from api.media.studio_recipe import BUILTINS
from api.skills.usage import checksum
from common.app_config import get_app_config
from tests.integration.test_studio_skills import LIB, Lab
from tests.support.creative_studio import key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration
Json = dict[str, Any]


def _motion(frames: int) -> Json:
    start = {"x": 320, "y": 440, "zoom": 105}
    return {"tool": "camera/1", "hold": {"edge": "start", "frames": frames}, "points": [{**start, "at": 0}, {**start, "at": 1500}, {"x": 480, "y": 540, "zoom": 130, "at": 10000}]}


def _body(b: Lab, recipe: Json) -> Json:
    return {**b.body, "package": {**b.body["package"], "recipe": recipe}}


def _trial(b: Lab, item: Json, **override: Any) -> Json:
    return {"revision_id": b.rev["id"], "target_id": b.clip, "start": 5, "end": 21, "frame": 8, "language": "zh", "skill": {"source": item["id"]}, **override}


def _compare(b: Lab, trial: Json) -> Json:
    return b.data("POST", b.path + "/skills/compare", headers=b.match, json=trial)


def _save(b: Lab) -> None:
    b.rev = b.save(b.path, b.rev, "Adopted")
    b.match = {"If-Match": '"' + b.rev["id"] + '"'}


def _adopt(b: Lab, job: Json, **trim: Any) -> str:
    assert job["state"] == "complete"
    d = b.rev["document"]
    take = key()
    d["shots"][0]["takes"].append({"id": take, "asset_id": job["items"][0]["asset_id"]})
    d["clips"][0].update(take_id=take, **trim)
    _save(b)
    return str(job["items"][0]["asset_id"])


def _kit(item: Json) -> str:
    return f"{LIB}/{item['series_id']}/editions/{item['id']}/kit"


def _rows(b: Lab) -> list[int | None]:
    with Session(b.env["engine"]) as db:
        return [db.scalar(select(func.count()).select_from(t)) for t in (StudioAsset, StudioShoot, StudioSkill)]


def test_capture_from_saved_cut_only_and_rebind_to_another_project(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Lab(image_http_api, monkeypatch)
    first = b.put(_body(b, _motion(3)))
    controls = {"strength": 80, "mirror": True, "reverse": True}
    trial = _trial(b, first, skill={"source": first["id"], "controls": controls})
    path = b.path + "/skills/capture"
    body = {"revision_id": b.rev["id"], "target_id": b.clip}
    quote = b.trial(first["id"], skill=trial["skill"])
    job = b.wait(b.approve(quote["offer"], quote["direction"]))
    b.request("POST", path, 409, headers=b.match, json=body)
    changed = _compare(b, trial)
    assert changed["previous"] is None
    assert changed["outcomes"] == {first["id"]: {"approved": 1, "completed": 1, "adjusted": 1, "on_cut": 0}}
    old = b.match
    target = key()
    b.rev["document"]["clips"].append({**b.rev["document"]["clips"][0], "id": target})
    aid = _adopt(b, job, frames=12, in_frame=2)
    b.request("POST", path, 412, headers=old, json=body)
    body["revision_id"] = b.rev["id"]
    b.request("POST", path, 428, json=body)
    b.request("POST", path, 404, actor="other", headers=b.match, json=body)
    b.request("POST", path, 422, headers=b.match, json={**body, "asset_id": aid})
    rows = _rows(b)
    result = b.data("POST", path, headers=b.match, json=body)
    assert result["asset_id"] == aid and result["shoot_id"] == job["id"] and len(result["asset_digest"]) == 64
    assert (result["offset"], result["used"], result["frames"]) == (2, 12, 16)
    assert result["camera"]["hold"] == {"frames": 3, "edge": "end"}
    assert result["camera"]["points"][0] == {"at": 0, "zoom": 124, "x": 520, "y": 540}
    assert result["controls"] == controls and not result["dispatches"]
    assert result["plate"]["asset_id"] == b.image != aid
    assert result["plate"]["in_frame"] == 0 and result["plate"]["fit"] == "cover" and result["plate"]["format"] == "wide"
    changed = _compare(b, _trial(b, first, target_id=target))
    assert changed["outcomes"][first["id"]]["on_cut"] == 1
    assert _rows(b) == rows

    # A new saved version is the first write. Nothing from the old project is rebound implicitly.
    prior = b.put(_body(b, _motion(20)))
    copy = b.put(_body(b, result["camera"]), prior)
    c = Lab(image_http_api, monkeypatch)
    c.rev["document"]["format"] = "tall"
    _save(c)
    baseline = _rows(c)
    too_short = _compare(c, _trial(c, copy))
    assert too_short["previous"]["problem"] == "skill_hold_fit" and "keys" not in too_short["previous"]
    rebound = _trial(c, copy, start=0, end=48, crop=735)
    before = _compare(c, rebound)
    assert before["crop"] == 735 and before["format"] == "tall" and not before["dispatches"] and not before["outcomes"]
    assert before["target_id"] == c.clip and before["target_id"] != b.clip
    assert [k["at"] for k in before["current"]["keys"]] == [0, 45, 47]
    assert [k["at"] for k in before["previous"]["keys"]] == [0, 19, 47]
    assert before["previous"]["id"] == prior["id"] and before["current"]["digest"] == checksum(copy["package"])
    assert _rows(c) == baseline
    bound = c.trial(copy["id"], start=0, end=48, crop=735)
    assert bound["direction"]["crop"] == 735 and bound["offer"]["scope"]["direction"]["crop"] == 735
    assert bound["direction"]["keys"] == before["current"]["keys"]
    assert not bound["offer"]["scope"]["cost"]["calls"]
    done = c.wait(c.approve(bound["offer"], bound["direction"]))
    assert done["state"] == "complete"
    assert _compare(c, rebound)["outcomes"] == {copy["id"]: {"approved": 1, "completed": 1, "adjusted": 1, "on_cut": 0}}
    _adopt(c, done, frames=48)
    rec = c.data("POST", c.path + "/skills/capture", headers=c.match, json={"target_id": c.clip, "revision_id": c.rev["id"]})
    assert rec["plate"]["crop"] == 735 and rec["camera"] == result["camera"] and "crop" not in rec["camera"]
    assert _compare(b, _trial(b, first, target_id=target)) == changed
    b.retire(first)
    b.request("POST", path, 409, headers=b.match, json=body)


def test_export_is_only_for_the_current_owner_and_the_exact_inspected_bytes(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Lab(image_http_api, monkeypatch)
    first = b.put({**b.body, "visibility": "team"})
    path = _kit(first)
    rows = _rows(b)
    meta = b.data("GET", path + "?language=ko")
    assert meta["digest"] == checksum(first["package"]) and meta["number"] == 1 and meta["edition_id"] == first["id"]
    assert json.loads(meta["reference"]) == first["package"]
    link = path + ".zip?language=ko&expected=" + meta["sha256"]
    raw = b.request("GET", link)
    assert raw.headers["content-type"] == "application/zip" and "attachment" in raw.headers["content-disposition"]
    assert sha256(raw.content).hexdigest() == meta["sha256"] and len(raw.content) == meta["bytes"]
    with ZipFile(BytesIO(raw.content)) as archive:
        assert archive.read(meta["name"] + "/SKILL.md").decode() == meta["instructions"]
        assert archive.read(meta["name"] + "/references/frame-map.json").decode() == meta["frame_map"]
        assert len(json.loads(meta["frame_map"])) == 287
        assert archive.read(meta["name"] + "/agents/openai.yaml").decode() == meta["host_policy"] == "policy:\n  allow_implicit_invocation: false\n"
        assert archive.read(meta["name"] + "/references/cairvo-skill.json").decode() == meta["reference"]
    for token in (first["series_id"], b.clip, b.rev["id"], b.image, b.env["ids"]["owner"]):
        assert token.encode() not in raw.content
    assert _rows(b) == rows
    b.request("GET", link.replace("=ko", "=en"), 409)
    b.request("GET", path + ".zip?language=en", 422)
    b.request("GET", path + "?language=de", 422)
    b.request("GET", path.replace("/" + first["series_id"] + "/editions", "/" + key() + "/editions") + "?language=en", 404)
    assert b.data("GET", LIB, actor="normal")["items"] and not b.data("GET", LIB, actor="other")["items"]
    for who in ("normal", "other"):
        b.request("GET", path + "?language=ko", 404, actor=who)
        b.request("GET", link, 404, actor=who)
    later = b.put(_body(b, _motion(2)), first)
    b.request("GET", path + "?language=en", 409)
    b.request("GET", link, 409)
    update = _kit(later)
    current = b.data("GET", update + "?language=zh")
    assert current["name"] == meta["name"] and current["number"] == 2
    b.retire(later)
    b.request("GET", update + ".zip?language=zh&expected=" + current["sha256"], 409)
    get_app_config().creative_studio.skills = frozenset()
    b.request("GET", link, 403)
    b.request("POST", b.path + "/skills/compare", 403, json=_trial(b, first), headers=b.match)


def test_title_control_group_does_not_count_matching_text_as_adoption(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Lab(image_http_api, monkeypatch)
    font = b.data("GET", "/creative/capabilities")["fonts"][0]["key"]
    layer = key()
    b.rev["document"]["board"].update(format="square", layers=[{"id": layer, "kind": "text", "text": "[LAN]", "font": font, "size": 52}])
    _save(b)
    prior = b.put(_body(b, {"tool": "title/1", "patterns": ["{text}"]}))
    item = b.put(_body(b, {"tool": "title/1", "patterns": ["[{text}]", "· {text} ·"]}), prior)
    target: Json = {"target_id": layer, "start": 0, "frame": 0, "end": 1}
    sample = _trial(b, item, skill={"source": item["id"], "value": "LAN"}, **target)
    before = _compare(b, sample)
    assert before["format"] == "square" and not before["dispatches"]
    assert before["current"]["captions"] == ["[LAN]", "· LAN ·"] and not before["current"]["keys"]
    assert before["previous"]["captions"] == ["LAN"] and not before["outcomes"]
    run = b.trial(item["id"], value="LAN", **target)
    assert b.wait(b.approve(run["offer"], run["direction"]))["state"] == "complete"
    assert _compare(b, sample)["outcomes"] == {item["id"]: {"approved": 1, "completed": 1, "adjusted": 0, "on_cut": None}}
    meta = b.data("GET", _kit(item) + "?language=zh")
    assert meta["frame_map"] is None
    assert "LAN" not in str(meta) and "title/1" in meta["reference"] and "[{text}]" in meta["reference"]
    b.request("POST", b.path + "/skills/compare", 409, headers=b.match, json={**sample, "model_id": key()})
    b.request("POST", b.path + "/skills/compare", 409, headers=b.match, json={**sample, "skill": {"source": prior["id"], "value": "LAN"}})
    b.request("POST", b.path + "/skills/compare", 412, headers={"If-Match": key()}, json=sample)
    b.request("POST", b.path + "/skills/compare", 409, headers=b.match, json={**sample, "skill": {"source": "push"}})
    b.request("POST", b.path + "/skills/capture", 409, headers=b.match, json={"revision_id": b.rev["id"], "target_id": layer})
    other = b.put({**_body(b, BUILTINS["choreo"].model_dump()), "model_id": b.chat()})
    b.request("GET", _kit(other) + "?language=en", 409)
    b.request("POST", b.path + "/skills/compare", 409, headers=b.match, json=_trial(b, other))


def test_manual_motion_can_be_recovered_but_inconsistent_evidence_cannot(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Lab(image_http_api, monkeypatch)
    request = {**b.initial, "action": "camera", "start": 12, "end": 25, "keys": [{"at": 12, "x": 565, "y": 455, "zoom": 108}, {"at": 24, "x": 505, "y": 560, "zoom": 127}]}
    job = b.wait(b.approve(b.quote(request), request))
    aid = _adopt(b, job, frames=13)
    path = b.path + "/skills/capture"
    body = {"target_id": b.clip, "revision_id": b.rev["id"]}
    result = b.data("POST", path, headers=b.match, json=body)
    assert result["controls"] is None and result["camera"]["points"][-1] == {**request["keys"][1], "at": 10000}
    # Move a second time over a trimmed video. The plate follows the original placement, not the new trim.
    b.rev["document"]["clips"][0].update(in_frame=2, frames=11)
    _save(b)
    again = {**request, "revision_id": b.rev["id"], "start": 2, "end": 9, "frame": 3, "keys": [{**request["keys"][0], "at": 2}, {**request["keys"][1], "at": 8}]}
    fresh = b.wait(b.approve(b.quote(again), again))
    new = _adopt(b, fresh, in_frame=1, frames=6)
    body["revision_id"] = b.rev["id"]
    info = b.data("POST", path, headers=b.match, json=body)
    assert info["plate"]["asset_id"] == aid and info["plate"]["in_frame"] == 4 and info["asset_id"] == new and info["offset"] == 1
    with Session(b.env["engine"]) as db:
        job_row = db.get(StudioShoot, fresh["id"])
        assert job_row
        scope = job_row.scope
        job_row.scope = {**scope, "materials": "0" * 64}
        db.commit()
    b.request("POST", path, 409, headers=b.match, json=body)
    with Session(b.env["engine"]) as db:
        job_row = db.get(StudioShoot, fresh["id"])
        assert job_row
        job_row.scope = scope
        asset = db.get(StudioAsset, new)
        assert asset
        asset.origin = {**asset.origin, "revision_id": key()}
        db.commit()
    b.request("POST", path, 409, headers=b.match, json=body)
