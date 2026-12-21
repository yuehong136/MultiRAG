"""Editor kit round trip over the same HTTP and storage boundary as a real editor."""

import hashlib
import json
import shutil
from copy import deepcopy
from importlib.resources import files
from io import BytesIO
from typing import Any
from zipfile import ZipFile

import pytest

from common.app_config import get_app_config
from tests.integration.test_creative_jobs import wait
from tests.support.creative_studio import key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources
from tests.support.studio_team import Team

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="media unavailable")]
Json = dict[str, Any]


def test_exchange(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Team(image_http_api, monkeypatch)
    image = s.image()
    take, shot, a, b, camera = key(), key(), key(), key(), key()
    keys = [{"at": 0, "x": 0, "y": 500, "zoom": 100}, {"at": 10000, "x": 500, "y": 1000, "zoom": 150}]
    s.rev["document"].update(
        shots=[{"id": shot, "title": "Sunrise", "note": "internal brief", "takes": [{"id": take, "asset_id": image}]}, {"id": key(), "title": "hidden alternate"}],
        clips=[{"id": a, "shot_id": shot, "take_id": take, "frames": 18}, {"id": b, "shot_id": shot, "frames": 10}],
        book={"cameras": [{"id": camera, "title": "Truck", "keys": keys}, {"id": key(), "title": "hidden rig", "keys": keys}]},
    )
    s.rev = s.save(s.path, s.rev)
    body: Json = {"kind": "package", "revision_id": s.rev["id"], "exchange": {"cameras": {b: camera}}}
    s.request("POST", s.path + "/exports", 422, headers=s.headers, json={**body, "kind": "review"})
    s.request("POST", s.path + "/exports", 422, headers=s.headers, json={**body, "exchange": {"cameras": {key(): camera}}})
    item = s.data("POST", s.path + "/exports", 202, headers=s.headers, json=body)
    url = s.path + "/jobs/" + item["id"]
    job = wait(s, url)
    assert job["state"] == "complete" and job["exchange"]
    blob = s.request("GET", url + "/content").content
    assert hashlib.sha256(blob).hexdigest() == job["sha256"]
    with ZipFile(BytesIO(blob)) as z:
        assert set(z.namelist()) == {"media/0.png", "media/1.png", "review.mp4", "exchange.json", "shots.usda"}
        manifest = z.read("exchange.json")
        sheet = json.loads(manifest)
        assert sheet["frames"] == 28 and sheet["fps"] == 24
        assert set(sheet["checksums"]) == set(z.namelist()) - {"exchange.json"}
        assert all(hashlib.sha256(z.read(k)).hexdigest() == v for k, v in sheet["checksums"].items())
        assert not any(x in str(sheet) for x in (image, "internal brief", "hidden", s.ids["owner"]))
        assert sheet["clips"][1]["camera"]["id"] == camera and not sheet["clips"][0]["camera"]
        assert sheet["clips"][1]["camera"]["version"] in z.read("shots.usda").decode()
    s.admit()
    s.request("GET", url + "/content", 403, actor="normal")
    s.request("GET", url + "/content", 404, actor="other")
    incoming: Json = {
        "schema_version": "studio-return/1",
        "fps": 24,
        "package_id": item["id"],
        "revision_id": s.rev["id"],
        "exchange_sha256": hashlib.sha256(manifest).hexdigest(),
        "clips": [{"id": b, "start": 0, "frames": 15, "in_frame": 0}, {"id": a, "start": 15, "frames": 13, "in_frame": 0}],
    }
    path = s.team + "/exchange"
    companion = s.request("GET", path + "/blender")
    assert companion.content == files("api.media").joinpath("studio_blender.py").read_bytes()
    assert companion.headers["content-type"] == "application/octet-stream"
    s.request("GET", path + "/blender", 403, actor="normal")
    s.request("POST", path, 403, actor="normal", headers=s.headers, json=incoming)
    s.request("POST", path, 422, headers=s.headers, json={**incoming, "media": "/new/source"})
    s.request("POST", path, 422, headers=s.headers, json={**incoming, "fps": 23})
    s.request("POST", path, 409, headers=s.headers, json={**incoming, "exchange_sha256": "0" * 64})
    s.request("POST", path, 412, headers={"If-Match": '"' + key() + '"'}, json=incoming)
    dupe = deepcopy(incoming)
    dupe["clips"][0]["id"] = a
    s.request("POST", path, 422, headers=s.headers, json=dupe)
    answer = s.data("POST", path, headers=s.headers, json=incoming)
    assert [clip["id"] for clip in answer["document"]["clips"]] == [b, a]
    assert answer["frames"] == 28 and len(answer["delta"]["items"]) == 2
    assert answer["document"]["book"] == s.rev["document"]["book"]
    assert s.data("GET", s.path)["revision"]["id"] == s.rev["id"]
    s.rev["document"] = answer["document"]
    s.rev = s.save(s.path, s.rev, "returned")
    assert s.rev["document"]["clips"][0]["id"] == b
    rejected = s.request("POST", path, 409, headers=s.headers, json=incoming)
    assert rejected.json()["detail"] == "exchange_stale"
    get_app_config().creative_studio.collaboration = frozenset()
    s.request("POST", s.path + "/exports", 404, headers=s.headers, json=body)
    s.request("GET", url + "/content", 404)
