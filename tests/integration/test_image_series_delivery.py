"""Publish through the same HTTP routes as the browser and read each PNG back independently."""

import asyncio
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import BytesIO
from typing import Any
from zipfile import ZipFile

import pytest
import sqlalchemy as sa
from PIL import Image
from sqlalchemy.orm import Session

from api.db.db_models import ImageSeriesRun
from api.db.services import layout_delivery, series_worker
from api.db.services.artwork_store import Owner, now
from api.db.services.file_service import FileService
from api.media.layout_protocol import SIZES
from tests.integration.test_image_artworks import VERSION, Studio, key
from tests.integration.test_image_series_http import create_series, match
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration


def plans(s: Studio, path: str, data: dict[str, Any]) -> dict[str, Any]:
    command = {"request_id": key(), "revision": data["revision"], "max_calls": 0, "plans": {}}
    for row in data["sheet"]["rows"]:
        if row["selected"]:
            proof = s.data("POST", path + "/plans", json={"revision": data["revision"], "row_id": row["id"]})
            assert [b["error"] for b in proof["boards"] if b["id"] in row["selected"]] == [None] * len(row["selected"])
            command["plans"][row["id"]] = proof["ticket"]
    return command


def edited(s: Studio, path: str, data: dict[str, Any], *, two: bool = False) -> dict[str, Any]:
    first, second = data["sheet"]["rows"]
    title, date = (f["id"] for f in data["fields"])
    for row, label, day in ((first, "SOL", "06.19"), (second, "ART", "06.28")):
        row.update(alias=label, values={title: label, date: day}, overrides={"wide": {"positions": {title: {"x": 0.28, "y": 0.1, "scale": 1}}}})
        if two:
            row["selected"] = ["square"]
    first["overrides"]["wide"]["values"] = {title: "ZZ"}
    return s.data("PATCH", path, json={"sheet": data["sheet"]}, headers=match(1))


def outputs(result: dict[str, Any]) -> list[dict[str, Any]]:
    return [o for row in result["items"] for o in row["outputs"]]


def test_six_layered_versions_and_verified_pack(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s, w, path, initial = create_series(image_http_api, monkeypatch)
    count = len(s.calls)
    original = s.data("GET", w)
    changed = edited(s, path, initial)
    command = plans(s, path, changed)
    end = path + "/runs"
    s.request("POST", end, 422, json={**command, "max_calls": 1})
    s.request("POST", end, 412, json={**command, "revision": 1})
    s.request("POST", end, 409, json={**command, "plans": {key(): "T" * 64}})
    invalid = command["plans"].copy()
    invalid[next(iter(invalid))] = "x" * 64
    s.request("POST", end, 409, json={**command, "plans": invalid})

    def submit(request_id: str) -> str:
        return str(s.data("POST", end, 202, json={**command, "request_id": request_id})["id"])

    with ThreadPoolExecutor(2) as pool:
        a, b = pool.map(submit, [command["request_id"], key()])
    assert a == b == submit(command["request_id"])
    run = end + "/" + a
    result = s.wait(run)
    assert result["state"] == "complete" and len(outputs(result)) == 6, result["items"]
    assert all(item["selected"] == ["square", "wide", "story"] for item in result["items"])
    s.request("GET", run, 404, "other")
    s.request("POST", end, 409, json={**command, "revision": 3})
    assert s.data("GET", path)["runs"][0]["id"] == a
    assert s.data("GET", w)["version_count"] == original["version_count"] + 6
    expected = []
    for row in result["items"]:
        for item in row["outputs"]:
            assert not item["reused"] and item["available"]
            version = s.data("GET", w + "/versions/" + item["version_id"])
            VERSION.validate(version)
            assert version["parent_version_id"] == initial["base_version_id"] and version["operation"] == "compose" and version["inputs"] == []
            titles = [layer["text"]["value"] for layer in version["output"]["layers"] if layer.get("text")]
            assert ("ZZ" if row["alias"] == "SOL" and item["id"] == "wide" else row["alias"]) in titles
            expected.append(item["version_id"])
    pack = run + "/export-packs"
    args = {"version_ids": expected, "manifest_digest": result["manifest_digest"]}
    s.request("POST", pack, 404, "other", json=args)
    s.request("POST", pack, 409, json={**args, "version_ids": [initial["base_version_id"]]})
    s.request("POST", pack, 409, json={**args, "manifest_digest": "f" * 64})
    full = s.request("POST", pack, json=args)
    assert full.content == s.request("POST", pack, json=args).content
    with ZipFile(BytesIO(full.content)) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert len(manifest) == 6 and len(archive.namelist()) == 7
        for file, entry in zip(archive.namelist()[:-1], manifest, strict=True):
            assert set(entry) == {"alias", "format", "version", "width", "height", "sha256", "status"}
            assert hashlib.sha256(archive.read(file)).hexdigest() == entry["sha256"]
            with Image.open(BytesIO(archive.read(file))) as img:
                assert img.size == SIZES[entry["format"]]
        single = s.request("POST", pack, json={**args, "version_ids": expected[:1], "format": "png"})
        assert single.content == archive.read(archive.namelist()[0]) and single.headers["content-type"] == "image/png"
    first = changed["sheet"]["rows"][0]
    first["values"][initial["fields"][0]["id"]] = "NEW"
    newer = s.data("PATCH", path, json={"sheet": changed["sheet"]}, headers=match(2))
    fresh = plans(s, path, newer)
    second = s.wait(end + "/" + s.data("POST", end, 202, json=fresh)["id"])
    assert [item["id"] for item in outputs(second) if not item["reused"]] == ["square", "story"]
    assert [o["sha256"] for o in second["items"][1]["outputs"]] == [o["sha256"] for o in result["items"][1]["outputs"]]
    assert s.data("GET", w)["version_count"] == original["version_count"] + 8 and len(s.calls) == count


def test_row_atomic_cleanup_and_retry_does_not_reissue_success(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s, w, path, initial = create_series(image_http_api, monkeypatch)
    data = edited(s, path, initial)
    command = plans(s, path, data)
    start = s.data("GET", w)["version_count"]
    count = len(s.calls)
    writes: list[str] = []
    original = layout_delivery.store_runtime_image

    def fail(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if len(writes) == 5:
            raise layout_delivery.PixelError("render_failed")
        blob = original(*args, **kwargs)
        writes.append(blob["id"])
        return blob

    end = path + "/runs"
    with monkeypatch.context() as local:

        def once(*args: Any, **kwargs: Any) -> dict[str, Any]:
            if len(writes) == 5:
                local.setattr(layout_delivery, "store_runtime_image", original)
            return fail(*args, **kwargs)

        local.setattr(layout_delivery, "store_runtime_image", once)
        run = end + "/" + s.data("POST", end, 202, json=command)["id"]
        partial = s.wait(run)
    assert partial["state"] == "partial" and len(outputs(partial)) == 3
    assert [row["state"] for row in partial["items"]] == ["failed", "complete"]
    assert s.data("GET", w)["version_count"] == start + 3
    for file in writes:
        with pytest.raises(layout_delivery.RuntimeAttachmentError):
            FileService.resolve_runtime_upload(s.owner, file)
    assert s.data("POST", end, 202, json=command)["state"] == "partial"
    retry = {"request_id": key(), "row_id": partial["items"][0]["id"], "max_calls": 0}
    s.request("POST", run + "/retry", 409, json={**retry, "row_id": partial["items"][1]["id"]})
    s.request("POST", run + "/retry", 202, json=retry)
    done = s.wait(run)
    assert done["state"] == "complete" and done["items"][1] == partial["items"][1]
    assert done["items"][0]["attempts"] == 2
    assert s.data("POST", run + "/retry", 202, json=retry) == done
    assert s.data("GET", w)["version_count"] == start + 6 and len(s.calls) == count


def test_reclaim_abandoned_lease_select_two_and_guard_export(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s, w, path, initial = create_series(image_http_api, monkeypatch)
    data = edited(s, path, initial, two=True)
    command = plans(s, path, data)
    before = s.data("GET", w)["version_count"]
    count = len(s.calls)

    async def dropped(*args: Any) -> None:
        pass

    with monkeypatch.context() as local:
        local.setattr(series_worker, "dispatch", dropped)
        run = s.data("POST", path + "/runs", 202, json=command)
    url = path + "/runs/" + run["id"]
    owner = Owner(s.owner, s.owner)
    lost = asyncio.run(series_worker._claim(owner, run["id"]))
    assert lost and not asyncio.run(series_worker._claim(owner, run["id"]))
    s.request("PATCH", path, 409, json={"sheet": data["sheet"]}, headers=match(2))
    s.request("DELETE", path, 409, headers={**match(2), "Idempotency-Key": key()})
    with Session(s.env["engine"]) as db:
        db.execute(sa.update(ImageSeriesRun).where(ImageSeriesRun.id == run["id"]).values(due_at=now() - timedelta(minutes=5)))
        db.commit()
    asyncio.run(series_worker.recover_once())
    asyncio.run(series_worker.recover_once())
    asyncio.run(series_worker._failed(lost, "stale_worker"))
    done = s.wait(url)
    assert done["state"] == "complete" and [row["attempts"] for row in done["items"]] == [2, 1]
    assert len(outputs(done)) == 2 and s.data("GET", w)["version_count"] == before + 2
    first, second = outputs(done)
    current = s.wait(w, ready=True)
    headers = {"If-Match": f'"artwork-{current["revision"]}"', "Idempotency-Key": key()}
    s.request("DELETE", w + "/versions/" + first["version_id"], headers=headers)
    pack = url + "/export-packs"
    args = {"manifest_digest": done["manifest_digest"], "version_ids": [first["version_id"], second["version_id"]]}
    s.request("POST", pack, 409, json=args)
    restored = s.data("GET", url)
    assert not outputs(restored)[0]["available"] and outputs(restored)[1]["available"]
    args["manifest_digest"] = restored["manifest_digest"]
    s.request("POST", pack, 409, json=args)
    s.request("POST", pack, json={**args, "version_ids": [second["version_id"]]})
    assert len(s.calls) == count


def test_cross_work_product_and_background_are_verified_before_and_after_use(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from common.app_config import get_app_config

    s, w, path, series = create_series(image_http_api, monkeypatch)
    source = s.generate(s.payload(n=2))
    artwork = source["artwork"]
    count = len(s.calls)

    def pin(index: int, role: str) -> str:
        entry = {"request_id": key(), "artwork_id": artwork["id"], "version_id": artwork["version_ids"][index], "role": role}
        return str(s.data("POST", w + "/project-assets", 201, json=entry)["id"])

    product = pin(0, "product")
    background = pin(1, "background")
    row, extra = series["sheet"]["rows"]
    row["background_id"] = background
    layer = series["objects"][0]["id"]
    row["products"] = {layer: product}
    row["selected"] = ["square"]
    extra["selected"] = []
    edited = s.data("PATCH", path, headers=match(1), json={"sheet": series["sheet"]})
    command = plans(s, path, edited)
    received = s.data("POST", path + "/runs", 202, json=command)
    run = path + "/runs/" + received["id"]
    result = s.wait(run)
    (output,) = outputs(result)
    version = s.data("GET", w + "/versions/" + output["version_id"])
    VERSION.validate(version)
    target = next(i for i in version["output"]["layers"] if i["layer_id"] == layer)
    assert target["source_file_id"] == source["images"][0]["id"]
    assert s.image(target["source_file_id"])
    s.image(target["source_file_id"], 404, "other")
    archive = run + "/export-packs"
    pack = {"version_ids": [output["version_id"]], "manifest_digest": result["manifest_digest"], "format": "png"}
    with monkeypatch.context() as local:
        local.setattr(get_app_config().image_artwork, "project_assets", frozenset())
        s.request("POST", archive, 403, json=pack)
        s.request("GET", run, 403)
    with Image.open(BytesIO(s.request("POST", archive, json=pack).content)) as png:
        pixel = png.getpixel((5, 5))
        assert isinstance(pixel, tuple) and pixel[:3] == (255, 255, 0)
    render = s.data("POST", w + "/versions/" + output["version_id"] + "/renders", 202, json={"request_id": key(), "purpose": "video_frame", "format": "png"})
    ready = s.wait(w + "/renders/" + render["id"])
    s.image(ready["file_id"], 404, "other")
    assert ready["state"] == "ready" and len(s.calls) == count
    s.request("DELETE", w + "/project-assets/" + product, 409, headers={"Idempotency-Key": key()})
    s.request("DELETE", path, headers={**match(2), "Idempotency-Key": key()})
    for asset in (product, background):
        s.request("DELETE", w + "/project-assets/" + asset, headers={"Idempotency-Key": key()})
    assert s.image(target["source_file_id"])
