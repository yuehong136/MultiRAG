"""Character kit through the HTTP service, native compositor and isolated storage."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db.db_models import StudioAsset
from api.media import studio_character as character
from api.media import studio_storage as storage
from tests.support.creative_studio import Workbench, key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration
Json = dict[str, Any]


def test_sample_rig_is_scoped_and_separate_from_production(image_http_api: Json, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    s = Workbench(image_http_api, monkeypatch)
    path = s.start()
    uri = path + "/samples/lan/1/model"
    s.request("GET", uri, 404, actor="other")
    s.request("GET", path + "/samples/lan/2/model", 404)
    sample = s.request("GET", uri)
    assert sample.headers["content-type"] == "model/gltf-binary"
    assert sample.headers["x-content-type-options"] == "nosniff"
    assert int(sample.headers["content-length"]) == len(sample.content) == 4_239_092
    assert sample.content[:4] == b"glTF" and sha256(sample.content).hexdigest() == character.SAMPLE_RIG_SHA256
    s.request("GET", path + "/performance/rigs/" + character.SAMPLE_RIG_SHA256, 404)
    assert not s.data("GET", path)["assets"]
    monkeypatch.setattr(character, "ROOT", tmp_path)
    s.request("GET", uri, 404)
    (tmp_path / "lan-1.glb").write_bytes(sample.content + b"changed")
    assert s.request("GET", uri, 409).json() == {"detail": "performance_asset_changed"}


def test_character_kit_roundtrip_and_exact_pose(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Workbench(image_http_api, monkeypatch)
    caps = s.data("GET", "/creative/capabilities")
    assert caps["lan"] and caps["pivots"]
    for pose in character.POSES:
        preview = s.request("GET", "/creative/samples/lan/" + pose + "/poster")
        with Image.open(BytesIO(preview.content)) as image:
            assert image.size == (832, 468) and image.format == "WEBP"
    s.request("GET", "/creative/samples/lan/gaze/poster", 422)
    path = s.start()
    dest = path + "/samples/lan"
    headers = {"Idempotency-Key": key()}
    body = {"language": "zh"}
    s.request("POST", dest, 404, actor="other", json=body, headers=headers)
    s.request("POST", dest, 422, json={**body, "source": "test"}, headers=headers)
    s.request("POST", dest, 422, json={"language": "fr"}, headers=headers)
    created = s.data("POST", dest, 201, json=body, headers=headers)
    assert s.data("POST", dest, 201, json=body, headers=headers) == created
    s.request("POST", dest, 409, json={"language": "en"}, headers=headers)
    s.request("POST", path + "/samples/windward", 409, json={"index": 0, "name": "a"}, headers=headers)
    snapshot = s.data("GET", path)
    items = {i["origin"]["piece"]: i for i in snapshot["assets"]}
    assert len(snapshot["assets"]) == len(items) == 12 and all(i["origin"]["kit"] == "lan/1" for i in items.values())
    assert items["hand"]["origin"]["socket"] == [801, 239]
    assert items["hand"]["name"] == "前臂与手掌"
    assert {i["id"] for i in created["items"]} == {i["id"] for i in items.values()}
    face = path + "/assets/" + items["profile"]["id"] + "/content/proxy"
    s.request("GET", face, 404, actor="other")
    with Image.open(BytesIO(s.request("GET", face).content)) as image:
        low, high = image.getchannel("A").getextrema()
        assert low == 0 and isinstance(high, (int, float)) and high >= 250  # Generated antialiased face has peak alpha 254.
    rev = snapshot["revision"]
    for pose in character.POSES:
        mounts = items[pose]["origin"]["pose"]
        assert len(mounts) == 8 and mounts[5]["id"] == ("gaze" if pose == "return" else "profile")
        layers = [{**m, "id": key(), "kind": "image", "asset_id": items[m["id"]]["id"]} for m in mounts]
        rev["document"]["board"]["layers"] = layers
        rev = s.save(path, rev, pose)
        original = s.data("POST", path + "/boards", 201, json={"name": "Frame", "revision_id": rev["id"]}, headers={"Idempotency-Key": key()})
        assert original["digest"] == items[pose]["digest"]
    with Session(s.env["engine"]) as db:
        records = list(db.scalars(select(StudioAsset).where(StudioAsset.project_id == path.split("/")[-1])))
        assert len(records) == 15 and sum(a.origin["kind"] == "board" for a in records) == 3


def test_character_aborts_entire_copy_on_storage_failure(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Workbench(image_http_api, monkeypatch)
    path = s.start()
    env = s.env

    def objects() -> set[str]:
        return {o.object_name for o in env["client"].list_objects(env["bucket"], recursive=True)}

    before = objects()
    put = storage.put

    def interrupted(space: str, source: Path, mime: str, staged: list[Json]) -> Json:
        result = put(space, source, mime, staged)
        if len(staged) == 7:
            raise OSError("stop")
        return result

    monkeypatch.setattr(storage, "put", interrupted)
    s.request("POST", path + "/samples/lan", 503, json={"language": "en"}, headers={"Idempotency-Key": key()})
    assert not s.data("GET", path)["assets"] and objects() == before
