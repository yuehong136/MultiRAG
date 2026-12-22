"""Original/derived bytes have independent ownership, including after legacy removal."""

from io import BytesIO
from typing import Any

import pytest
from PIL import Image
from sqlalchemy.orm import Session

from api.db.db_models import StudioAsset
from api.media.studio_storage import bucket
from tests.integration.test_image_artworks import BATCH, Studio
from tests.support.creative_studio import ROOT, Workbench, key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration


def picture(color: str) -> bytes:
    blob = BytesIO()
    with Image.new("RGB", (300, 300), color) as image:
        image.save(blob, format="PNG")
    return blob.getvalue()


def test_media_is_private(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s = Workbench(image_http_api, monkeypatch)
    path = s.start()
    first = picture("#213456")
    headers = {"Idempotency-Key": key()}
    req = {"file": ("山谷.png", first, "application/octet-stream")}
    image = s.data("POST", path + "/uploads", 201, files=req, headers=headers)
    assert image["kind"] == "image" and image["name"] == "山谷.png" and "files" not in image
    assert s.data("POST", path + "/uploads", 201, files=req, headers=headers) == image
    s.request("POST", path + "/uploads", 409, files={"file": ("file.png", picture("red"))}, headers=headers)
    s.request("POST", path + "/uploads", 422, files={"file": ("not.png", b"<html>not an image</html>")}, headers={"Idempotency-Key": key()})
    dest = path + "/assets/" + image["id"] + "/content/"
    s.request("GET", dest + "proxy", 404, actor="other")
    assert s.request("GET", dest + "original").content == first
    part = s.request("GET", dest + "original", 206, headers={"Range": "bytes=4-9"})
    assert part.content == first[4:10] and part.headers["content-range"] == f"bytes 4-9/{len(first)}"
    s.request("GET", dest + "original", 416, headers={"Range": "bytes=1000000-"})
    rev = s.data("GET", path)["revision"]
    rev["document"]["board"]["layers"] = [{"kind": "image", "asset_id": image["id"], "id": key(), "fit": "cover"}, {"kind": "rect", "id": key(), "color": "#ff0000", "width": 100}]
    rev = s.save(path, rev)
    tile = s.data("GET", ROOT)["items"][0]["branches"][0]
    assert tile["cover_id"] == image["id"] and tile["layers"] == 2 and tile["frames"] == 0
    assert tile["board_preview"] == {"revision_id": rev["id"], "frozen_id": None}
    thumb = path + "/revisions/" + rev["id"] + "/board-poster"
    s.request("GET", thumb, 404, actor="other")
    preview = s.request("GET", thumb)
    assert preview.headers["content-type"] == "image/webp"
    assert "no-store" in preview.headers["cache-control"]
    with Image.open(BytesIO(preview.content)) as view:
        assert view.size == (420, 236)
        edge, center = view.getpixel((5, 100)), view.getpixel((220, 100))
        assert isinstance(edge, tuple) and isinstance(center, tuple) and edge[0] > 235 and center[0] < 50
    assert len(s.data("GET", path)["assets"]) == 1
    proof = s.data("POST", path + "/boards", 201, json={"name": "Hero", "revision_id": rev["id"]}, headers={"Idempotency-Key": key()})
    frozen = s.data("GET", ROOT)["items"][0]["branches"][0]
    assert frozen["cover_id"] == proof["id"]
    assert frozen["board_preview"] == {"revision_id": rev["id"], "frozen_id": proof["id"]}
    assert s.data("GET", ROOT, actor="other")["items"] == []
    pixels = s.request("GET", path + "/assets/" + proof["id"] + "/content/original")
    with Image.open(BytesIO(pixels.content)) as result:
        assert result.size == (1280, 720)
        with result.convert("RGB") as rgb:
            assert rgb.getpixel((1, 1)) == (255, 0, 0) and rgb.getpixel((500, 10)) == (33, 52, 86)
    uses = s.data("GET", path + "/assets/" + image["id"] + "/uses")
    assert len(uses["items"]) == 1 and uses["items"][0]["track"] == "board"
    with Session(s.env["engine"]) as db:
        saved = db.get(StudioAsset, image["id"])
        assert saved
        s.env["storage"].rm(bucket(saved.tenant_id, saved.owner_id), saved.files["proxy"]["key"] + "/0.part")
    s.request("GET", dest + "proxy", 409)
    retry = path + "/uploads?replace=" + image["id"]
    s.request("POST", retry, 409, files={"file": ("new.png", picture("black"))}, headers={"Idempotency-Key": key()})
    assert s.data("POST", retry, 201, files=req, headers={"Idempotency-Key": key()})["id"] == image["id"]
    assert s.request("GET", dest + "proxy").content.startswith(b"\x89PNG")
    assert s.data("GET", path)["revision"] == rev
    rev["document"]["board"]["layers"][0]["visible"] = False
    rev["document"]["board"]["color"] = "#33ee66"
    current = s.save(path, rev)
    card = s.data("GET", ROOT)["items"][0]["branches"][0]
    assert card["cover_id"] is None and card["board_preview"] == {"revision_id": current["id"], "frozen_id": None}
    assert s.request("GET", thumb).content == preview.content
    # Unavailable layers that aren't visible must not be read, or replaced with a previous frozen pose.
    with Session(s.env["engine"]) as db:
        restored = db.get(StudioAsset, image["id"])
        assert restored
        s.env["storage"].rm(bucket(restored.tenant_id, restored.owner_id), restored.files["poster"]["key"] + "/0.part")
    s.request("GET", thumb, 409)
    with Image.open(BytesIO(s.request("GET", path + "/revisions/" + current["id"] + "/board-poster").content)) as latest:
        green = latest.getpixel((220, 100))
        assert isinstance(green, tuple) and green[1] > 215
    another = s.start()
    s.request("GET", another + "/revisions/" + current["id"] + "/board-poster", 404)
    empty = s.data("GET", another)["revision"]["id"]
    s.request("GET", another + "/revisions/" + empty + "/board-poster", 404)


def test_gallery_copy(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    old = Studio(image_http_api, monkeypatch)
    s = Workbench(image_http_api, monkeypatch)
    path = s.start()
    payload = old.payload()
    payload.pop("artwork_context")
    item = old.generate(payload)
    file = item["images"][0]["id"]
    original = old.image(file)
    body = {"kind": "gallery", "source_id": item["id"], "file_id": file, "name": "Original"}
    s.request("POST", path + "/copies", 404, json={**body, "file_id": key()}, headers={"Idempotency-Key": key()})
    result = s.data("POST", path + "/copies", 201, json=body, headers={"Idempotency-Key": key()})
    old.request("DELETE", BATCH + "/" + item["id"])
    assert s.request("GET", path + "/assets/" + result["id"] + "/content/original").content == original
    assert len(old.calls) == 1


def test_sample_copies_fixed_originals_only(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s = Workbench(image_http_api, monkeypatch)
    assert s.data("GET", "/creative/capabilities")["windward"]
    path = s.start()
    endpoint = path + "/samples/windward"
    headers = {"Idempotency-Key": key()}
    body = {"name": "A sail", "index": 0}
    s.request("POST", endpoint, 404, actor="other", json=body, headers=headers)
    for bad in ({"index": -1}, {"index": 3}, {"index": False}, {"url": "/other.jpg"}):
        s.request("POST", endpoint, 422, json={**body, **bad}, headers=headers)
    item = s.data("POST", endpoint, 201, json=body, headers=headers)
    assert s.data("POST", endpoint, 201, json=body, headers=headers) == item
    s.request("POST", endpoint, 409, json={**body, "index": 2}, headers=headers)
    for i in (1, 2):
        s.data("POST", endpoint, 201, json={**body, "index": i}, headers={"Idempotency-Key": key()})
    assets = s.data("GET", path)["assets"]
    assert len({a["digest"] for a in assets}) == len(assets) == 3
    assert item["origin"] == {"kind": "sample", "index": 0}
    original = path + "/assets/" + item["id"] + "/content/original"
    s.request("GET", original, 404, actor="other")
    with Image.open(BytesIO(s.request("GET", original).content)) as source:
        assert source.format == "JPEG" and source.width >= 1280
