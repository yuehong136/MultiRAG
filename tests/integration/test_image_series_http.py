"""Private series sheets, layer-aware project assets and deletion barriers over HTTP."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from typing import Any

import pytest
import requests

from common.app_config import get_app_config
from tests.integration.test_image_artworks import ROOT, Studio, key
from tests.integration.test_image_template_http import _start
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration


def create_series(env: dict[str, Any], patch: pytest.MonkeyPatch, *, flat: bool = False) -> tuple[Studio, str, str, dict[str, Any]]:
    s, w, _, args, _ = _start(env, patch, flat=flat)
    saved = s.data("POST", w + "/templates", 201, json=args)
    s.request("GET", w + "/series", 403)
    cfg = get_app_config().image_artwork
    patch.setattr(cfg, "series", cfg.read)
    s.request("GET", w + "/project-assets", 403)
    patch.setattr(cfg, "project_assets", cfg.read)
    cmd = {"template_id": saved["id"], "request_id": key()}
    first = s.request("POST", w + "/series", 201, json=cmd)
    assert first.headers["etag"] == '"series-1"'
    sheet = first.json()["data"]
    assert s.data("POST", w + "/series", 201, json=cmd) == sheet
    assert len(s.data("GET", w + "/series")["items"]) == 1
    assert len(sheet["sheet"]["rows"]) == 2 and sheet["revision"] == 1
    return s, w, w + "/series/" + sheet["id"], sheet


def match(revision: int) -> dict[str, str]:
    return {"If-Match": f'"series-{revision}"'}


def test_private_sheet_conflict_and_recovery(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s, w, path, initial = create_series(image_http_api, monkeypatch)
    assert [f["role"] for f in initial["fields"]] == ["headline", "date"]
    before = len(s.calls)
    s.request("GET", path, 404, "other")
    s.request("GET", path, 403, "api")
    s.request("DELETE", w + "/templates/" + initial["template_id"], 409, headers={"Idempotency-Key": key()})
    bad = deepcopy(initial["sheet"])
    bad["rows"][0]["values"][key()] = "private"
    assert b"private" not in s.request("PATCH", path, 422, json={"sheet": bad}, headers=match(1)).content
    s.request("PATCH", path, 428, json={"sheet": initial["sheet"]})

    def save(name: str) -> int:
        data = deepcopy(initial["sheet"])
        data["rows"].reverse()
        data["name"] = name
        return requests.patch(s.env["base"] + "/api/v1" + path, headers={"Authorization": "Bearer " + s.env["tokens"]["owner"], **match(1)}, json={"sheet": data}, timeout=10).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(save, ["first", "second"])) == [200, 412]
    updated = s.data("GET", path)
    assert updated["revision"] == 2 and updated["sheet"]["rows"] == initial["sheet"]["rows"][::-1]
    fork = s.data("POST", w + "/series", 201, json={"template_id": initial["template_id"], "sheet": initial["sheet"], "request_id": key()})
    assert fork["id"] != initial["id"] and fork["sheet"] == initial["sheet"]
    s.request("DELETE", path, 412, headers={**match(1), "Idempotency-Key": key()})
    headers = {**match(2), "Idempotency-Key": key()}
    s.request("DELETE", path, headers=headers)
    s.request("DELETE", path, headers=headers)
    s.request("GET", path, 404)
    s.request("DELETE", w + "/series/" + fork["id"], headers={**match(1), "Idempotency-Key": key()})
    s.request("DELETE", w + "/templates/" + initial["template_id"], headers={"Idempotency-Key": key()})
    assert len(s.calls) == before


def test_pinned_assets_remain_private_and_require_release(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s, w, path, initial = create_series(image_http_api, monkeypatch)
    other = s.generate(s.payload(n=2))["artwork"]
    source = ROOT + "/" + other["id"]
    s.wait(source, ready=True)
    chosen = other["version_ids"][0]
    add = {"artwork_id": other["id"], "version_id": chosen, "request_id": key(), "role": "background"}
    shelf = w + "/project-assets"
    s.request("POST", shelf, 404, "other", json=add)
    s.request("POST", shelf, 404, json={**add, "version_id": initial["base_version_id"]})
    s.request("POST", shelf, 404, json={**add, "layer_id": key()})
    item = s.data("POST", shelf, 201, json=add)
    assert item["thumbnail_file_id"] and "file_id" not in item
    assert s.data("POST", shelf, 201, json={**add, "request_id": key()}) == item
    assert s.data("GET", shelf)["items"] == [item]
    s.request("GET", shelf, 404, "other")
    impact = s.data("GET", source + "/deletion-impact", params={"version_id": chosen})
    assert impact["project_assets"] == 1
    headers = {"If-Match": f'"artwork-{impact["revision"]}"', "Idempotency-Key": key()}
    assert s.request("DELETE", source + "/versions/" + chosen, 409, headers=headers).json()["detail"] == "asset_in_use"
    sheet = initial["sheet"]
    first = sheet["rows"][0]
    first["products"] = {initial["objects"][0]["id"]: item["id"]}
    s.request("PATCH", path, 422, json={"sheet": sheet}, headers=match(1))
    first["products"] = {}
    first["background_id"] = item["id"]
    s.request("PATCH", path, json={"sheet": sheet}, headers=match(1))
    with monkeypatch.context() as local:
        local.setattr(get_app_config().image_artwork, "project_assets", frozenset())
        s.request("GET", path, 403)
        s.request("GET", shelf, 403)
    remove = shelf + "/" + item["id"]
    s.request("DELETE", remove, 409, headers={"Idempotency-Key": key()})
    first["background_id"] = None
    s.request("PATCH", path, json={"sheet": sheet}, headers=match(2))
    s.request("DELETE", remove, headers={"Idempotency-Key": key()})
    s.request("DELETE", source + "/versions/" + chosen, headers=headers)
    assert not s.data("GET", shelf)["items"]


def test_preview_six_sizes_and_report_one_missing_value(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s, w, path, series = create_series(image_http_api, monkeypatch)
    start = s.data("GET", w)
    count = len(s.calls)
    rows = series["sheet"]["rows"]
    field = series["fields"][0]["id"]
    rows[0]["values"][field] = "SOL"
    rows[0]["overrides"]["wide"] = {"values": {field: ""}}
    rows[1]["values"][field] = "ART"
    s.request("PATCH", path, headers=match(1), json={"sheet": series["sheet"]})
    plan = path + "/plans"
    check = {"row_id": rows[0]["id"], "revision": 2}
    s.request("POST", plan, 412, json={**check, "revision": 1})
    s.request("POST", plan, 404, json={**check, "row_id": key()})
    a, b = [s.data("POST", plan, json={**check, "row_id": row["id"]}) for row in rows]
    assert a["ticket"] != b["ticket"] and a["provider_calls"] == b["provider_calls"] == 0
    assert [cell["error"] for cell in a["boards"]] == [None, "field_required", None]
    assert a["boards"][1]["issue_layer_id"] == field
    assert [cell["error"] for cell in b["boards"]] == [None, "text_overlap", None]
    assert b["boards"][1]["issue_layer_id"] == field
    rows[1]["overrides"]["wide"] = {"positions": {field: {"x": 0.28, "y": 0.1, "scale": 1}}}
    s.request("PATCH", path, headers=match(2), json={"sheet": series["sheet"]})
    corrected = s.data("POST", plan, json={"revision": 3, "row_id": rows[1]["id"]})
    assert [cell["error"] for cell in corrected["boards"]] == [None, None, None]
    assert all(cell["png"] for cell in corrected["boards"])
    assert len(s.calls) == count and s.data("GET", w)["version_count"] == start["version_count"]
