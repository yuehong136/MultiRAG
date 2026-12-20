"""Owner-scoped filling and delivery through HTTP, Postgres and the physical runtime file store."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from io import BytesIO
from typing import Any

import pytest
from PIL import Image

from common.app_config import get_app_config
from tests.integration.test_image_artworks import BATCH, ROOT, VERSION, Studio, key
from tests.integration.test_image_layouts import draft, setup
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration


def _start(env: dict[str, Any], patch: pytest.MonkeyPatch, *, flat: bool = False) -> tuple[Studio, str, str, dict[str, Any], dict[str, Any]]:
    s, w, base, new = setup(env, patch, flat=flat)
    assert not s.data("GET", ROOT + "/capabilities")["templates"]
    s.request("GET", w + "/templates", 403)
    access = get_app_config().image_artwork
    patch.setattr(access, "templates", access.read)
    caps = s.data("GET", ROOT + "/capabilities")
    assert caps["templates"]
    path, row, etag = draft(s, w, new)
    caption = {"value": "07.21", "size_px": 44, "line_height_px": 66, "align": "center", "color": "#222222", "font_key": caps["fonts"][0]["key"]}
    args = {
        "draft_id": row["id"],
        "revision": 1,
        "request_id": key(),
        "name": "Deck",
        "protected_ids": [] if flat else [row["state"]["output"]["layers"][1]["layer_id"]],
        "fields": [{"role": "headline", "caption": {**caption, "value": "Title"}}, {"role": "date", "caption": caption}],
    }
    return s, w, base, args, etag


def _apply(s: Studio, w: str, base: str, template: str) -> tuple[str, dict[str, Any], dict[str, str]]:
    endpoint = w + "/templates/" + template + "/drafts"
    command = {"request_id": key(), "base_version_id": base}
    s.request("POST", endpoint, 404, json={**command, "base_version_id": key()})
    response = s.request("POST", endpoint, 201, json=command)
    row = response.json()["data"]
    assert s.data("POST", endpoint, 201, json=command)["id"] == row["id"]
    assert row["base_version_id"] == base and row["state"]["template"]["id"] == template
    return w + "/drafts/" + row["id"], row, {"If-Match": response.headers["ETag"]}


def test_freeze_scope_immutable_rules_and_independent_lifetimes(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s, w, base, args, etag = _start(image_http_api, monkeypatch)
    end = w + "/templates"
    s.request("GET", end, 403, "api")
    s.request("POST", end, 404, "other", json=args)
    s.request("POST", end, 412, json={**args, "revision": 2})
    s.request("POST", end, 422, json={**args, "protected_ids": [key()]})
    s.request("POST", end, 422, json={**args, "source_file_id": key()})

    def create(_: int) -> dict[str, Any]:
        return s.data("POST", end, 201, json=args)

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(create, [0, 1])
    assert first == second and first["protected_count"] == 1 and first["fields"] == ["headline", "date"]
    assert s.data("GET", end) == {"items": [first]}
    s.request("GET", end, 404, "other")
    s.request("POST", end, 409, json={**args, "name": "different"})
    s.request("DELETE", w + "/drafts/" + args["draft_id"], headers=etag)
    info = s.data("GET", w + "/deletion-impact", params={"version_id": base})
    assert info["templates"] == 1
    denied = s.request("DELETE", w + "/versions/" + base, 409, headers={"If-Match": f'"artwork-{info["revision"]}"', "Idempotency-Key": key()})
    assert denied.json()["detail"] == "template_in_use"
    path, row, match = _apply(s, w, base, first["id"])
    s.request("GET", path, 404, "other")
    state = row["state"]
    with monkeypatch.context() as local:
        local.setattr(get_app_config().image_artwork, "templates", frozenset())
        s.request("GET", path, 403)
        assert not s.data("GET", w + "/drafts", params={"base_version_id": base})["items"]
        s.request("POST", path + "/plans", 403, json={"revision": 1})
    bad = deepcopy(state)
    bad["template"]["fields"][0]["caption"]["color"] = "#ffffff"
    s.request("POST", w + "/drafts", 422, json={"base_version_id": base, "request_id": key(), "fork": True, "state": bad})
    for change in [bad, {**state, "template": None}, {**state, "locked": []}, {**state, "template": {**state["template"], "id": key()}}]:
        s.request("PATCH", path, 422, json={"state": change}, headers=match)
    delete = {"Idempotency-Key": key()}
    url = end + "/" + first["id"]
    s.request("DELETE", url, 404, "other", headers=delete)
    for _ in range(2):
        s.request("DELETE", url, headers=delete)
    assert not s.data("GET", end)["items"]
    s.request("POST", url + "/drafts", 404, json={"base_version_id": base, "request_id": key()})
    state["template"]["fields"][0]["caption"]["value"] = "New"
    changed = s.data("PATCH", path, json={"state": state}, headers=match)
    assert changed["revision"] == 2
    s.request("PATCH", path, 412, json={"state": state}, headers=match)
    # Resolving a stale write must work after removing the library entry.
    # Only a surviving owner-scoped draft can vouch for the frozen rules.
    state["template"]["fields"][0]["caption"]["value"] = "Local"
    fork = {"base_version_id": base, "request_id": key(), "fork": True, "state": state}
    s.request("POST", w + "/drafts", 404, "other", json=fork)
    copy = s.request("POST", w + "/drafts", 201, json=fork)
    local_row = copy.json()["data"]
    assert local_row["id"] != row["id"] and local_row["state"] == state
    assert s.data("GET", path)["state"] == changed["state"]
    assert not s.data("GET", end)["items"]
    s.request("POST", w + "/drafts", 422, json={**fork, "request_id": key(), "state": bad})
    s.request("DELETE", path, headers={"If-Match": f'"draft-{row["id"]}-2"'})
    s.request("DELETE", w + "/drafts/" + local_row["id"], headers={"If-Match": copy.headers["ETag"]})
    s.request("POST", w + "/drafts", 404, json={**fork, "request_id": key()})


@pytest.mark.parametrize("flat", [False, True])
def test_derived_template_fields_remain_editable_no_generation(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, flat: bool) -> None:
    s, w, base, args, _ = _start(image_http_api, monkeypatch, flat=flat)
    template = s.data("POST", w + "/templates", 201, json=args)
    before = s.data("GET", w)
    path, row, match = _apply(s, w, base, template["id"])
    original = row["state"]
    state = deepcopy(original)
    title, date = state["template"]["fields"]
    title["caption"]["value"] = "Changed"
    title["overrides"]["square"] = "Solo"
    date["caption"]["value"] = "08.22"
    current = s.data("PATCH", path, json={"state": state}, headers=match)
    assert current == s.data("GET", path)
    proof = s.data("POST", path + "/plans", json={"revision": 2})
    assert proof["provider_calls"] == 0 and proof["can_publish"], [b["error"] for b in proof["boards"]]
    command = {"draft_id": row["id"], "request_id": key(), "revision": 2, "plan_digest": proof["plan_digest"]}
    result = s.data("POST", w + "/derivations", 201, json=command)
    assert result == s.data("POST", w + "/derivations", 201, json=command)
    assert set(result["boards"]) == {"square", "story"} and result["template_id"] == template["id"]
    after = s.wait(w, ready=True)
    assert after["version_count"] == before["version_count"] + 2 and after["primary_version_id"] == before["primary_version_id"]
    for board, child in result["boards"].items():
        version = s.data("GET", w + "/versions/" + child)
        VERSION.validate(version)
        assert version["parent_version_id"] == base and not version["inputs"]
        output = version["output"]
        by_id = {v["layer_id"]: v for v in output["layers"]}
        added = by_id[title["layer_id"]]
        assert added["text"]["value"] == ("Solo" if board == "square" else "Changed")
        assert by_id[date["layer_id"]]["text"]["value"] == "08.22"
        file = added["source_file_id"]
        with Image.open(BytesIO(s.image(file))) as blank:
            assert blank.getchannel("A").getbbox() is None
        s.image(file, 404, "other")
        added["text"]["value"] = "Again"
        revised = s.data("POST", w + "/versions", 201, json={"parent_version_id": child, "operation": "compose", "request_id": key(), "output": output})
        VERSION.validate(revised)
        assert revised["output"] == output
    assert _apply(s, w, base, template["id"])[1]["state"] == original
    assert len(s.calls) == (1 if flat else 2)


def test_collision_blocks_paid_ticket_and_direct_publish_but_leaves_other_sizes_usable(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s, w, base, args, _ = _start(image_http_api, monkeypatch)
    template = s.data("POST", w + "/templates", 201, json=args)
    path, row, match = _apply(s, w, base, template["id"])
    state = row["state"]
    title = state["template"]["fields"][0]["layer_id"]
    state["boards"][0]["positions"] = [{"layer_id": title, "x": 0.33, "y": 0.4, "scale": 0.6}]
    current = s.request("PATCH", path, json={"state": state}, headers=match)
    proof = s.data("POST", path + "/plans", json={"revision": 2})
    board = proof["boards"][0]
    assert not proof["can_publish"] and board["png"] and board["error"] == "text_overlap" and board["issue_layer_id"] == title
    s.request("POST", path + "/background-plans", 422, json={"revision": 2, "model_id": s.openai, "prompt": "test"})
    s.request("POST", w + "/derivations", 422, json={"draft_id": row["id"], "revision": 2, "request_id": key(), "plan_digest": proof["plan_digest"]})
    state["boards"][0]["selected"] = False
    s.request("PATCH", path, json={"state": state}, headers={"If-Match": current.headers["etag"]})
    proof = s.data("POST", path + "/plans", json={"revision": 3})
    assert proof["can_publish"] and proof["deliverables"] == 1 and len(s.calls) == 2


def test_reviewed_background_is_retained_by_template_and_instance_without_rebilling(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s, w, base, args, match = _start(image_http_api, monkeypatch)
    path = w + "/drafts/" + args["draft_id"]
    opts = {"revision": 1, "model_id": s.openai, "prompt": "test"}
    quote = s.data("POST", path + "/background-plans", json=opts)
    run = {**opts, "request_id": key(), "max_calls": 1, "plan_id": quote["plan_id"], "plan_digest": quote["plan_digest"], "confirm_unpriced": True}
    batch = s.data("POST", path + "/background-runs", 202, json=run)["batch_id"]
    assert s.wait(BATCH + "/" + batch)["state"] == "succeeded"
    s.request("POST", w + "/templates", 409, json=args)
    candidate = s.data("GET", path)["candidate"]
    accepted = s.data("POST", path + "/candidate", json={"candidate_id": candidate["id"], "decision": "accept"}, headers=match)
    template = s.data("POST", w + "/templates", 201, json={**args, "revision": accepted["revision"]})
    assert template["has_background"]
    s.request("DELETE", path, headers={"If-Match": f'"draft-{args["draft_id"]}-2"'})
    s.request("DELETE", BATCH + "/" + batch, 409)
    path, row, match = _apply(s, w, base, template["id"])
    assert row["candidate"]["accepted"] and row["candidate"]["batch_id"] == batch
    s.request("DELETE", w + "/templates/" + template["id"], headers={"Idempotency-Key": key()})
    s.request("DELETE", BATCH + "/" + batch, 409)
    plan = s.data("POST", path + "/plans", json={"revision": 1})
    assert plan["can_publish"]
    result = s.data("POST", w + "/derivations", 201, json={"draft_id": row["id"], "revision": 1, "request_id": key(), "plan_digest": plan["plan_digest"]})
    assert len(s.calls) == 3 and result["background_batch_id"] == batch
    s.request("DELETE", path, headers=match)
    s.request("DELETE", BATCH + "/" + batch)
    s.wait(w, ready=True)
    for version_id in result["version_ids"]:
        version = s.data("GET", w + "/versions/" + version_id)
        VERSION.validate(version)
        assert s.image(version["output"]["layers"][0]["source_file_id"])
