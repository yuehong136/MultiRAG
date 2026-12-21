"""The long-form map never mutates the owner's cut or grants access to another principal."""

from typing import Any

import pytest

from tests.integration.test_studio_missions import Stage
from tests.support.creative_studio import key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration
Json = dict[str, Any]


class Reel(Stage):
    def __init__(self, env: Json, patch: pytest.MonkeyPatch) -> None:
        super().__init__(env, patch)
        self.flags.sequence = self.flags.enabled
        self.role, self.old, self.new, self.third, self.fourth = (key() for _ in range(5))
        # Release the last placement before inserting shots ahead of it, then protect it again in the new cut.
        self.rev["document"]["clips"][-1]["locked"] = False
        self.sync()
        doc = self.rev["document"]
        doc["clips"][-1]["locked"] = True
        clips = doc["clips"]
        scenes = [{"id": key(), "title": title, "note": "unpublished stage note"} for title in ("Quay", "Swell", "Return")]
        doc["book"] = {
            "episodes": [{"id": key(), "title": "Tide", "scenes": scenes}],
            "roles": [{"id": self.role, "kind": "prop", "versions": [{"id": self.old, "name": "Ochre"}, {"id": self.new, "name": "Vermilion", "note": "custom sail"}]}],
        }
        clips[2:2] = [{**clips[0], "id": self.third}, {**clips[0], "id": self.fourth}]
        for i, c in enumerate(clips[:4]):
            pins = [] if i == 1 else [{"role_id": self.role, "version_id": self.new if i == 0 else self.old, "exception": "flashback" if i == 3 else ""}]
            c["script"] = {"scene_id": scenes[min(i, 2)]["id"], "pins": pins}
        self.sync()
        self.map = self.path + "/continuity"


def test_owner_map_and_explicit_repairs(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Reel(image_http_api, monkeypatch)
    url = b.map + "?revision_id=" + b.rev["id"]
    b.request("GET", url, 428)
    b.request("GET", url, 404, actor="other", headers=b.match)
    result = b.data("GET", url, headers=b.match)
    assert result["blocks"] == [None, None, None, None, "locked"]
    assert [g["index"] for g in result["groups"]] == [0, 1, 2, 4]
    track = result["threads"][0]["uses"]
    assert [(u["index"], u["status"], u["change"], u["gap"]) for u in track] == [(0, "current", False, 0), (2, "stale", True, 1), (3, "exception", False, 0)]
    cmd = {"revision_id": b.rev["id"], "role_id": b.role, "version_id": b.old, "targets": [b.third], "action": "align"}
    preview = b.map + "/preview"
    fixed = b.data("POST", preview, json=cmd, headers=b.match)
    assert fixed["dispatches"] == 0 and fixed["base"] == b.rev["id"]
    assert [i["id"] for i in fixed["impact"]["placements"]] == [b.third]
    assert fixed["document"]["clips"][2]["script"]["pins"][0]["version_id"] == b.new
    assert b.data("GET", b.path)["revision"] == b.rev
    assert b.data("GET", url, headers=b.match) == result
    waiver = b.data("POST", preview, json={**cmd, "action": "exception", "reason": "Intentional fade"}, headers=b.match)
    assert waiver["document"]["clips"][2]["script"]["pins"][0]["exception"] == "Intentional fade"
    attach = {**cmd, "action": "attach", "targets": [b.second], "version_id": b.new}
    inserted = b.data("POST", preview, json=attach, headers=b.match)
    assert inserted["document"]["clips"][1]["script"]["pins"][0]["version_id"] == b.new
    for bad in ({**cmd, "targets": [b.third, b.fourth]}, {**cmd, "version_id": b.new}, {**attach, "targets": [b.hidden]}, {**cmd, "targets": [key()]}):
        b.request("POST", preview, 409, json=bad, headers=b.match)
    b.request("POST", preview, 422, json={**cmd, "action": "exception"}, headers=b.match)
    b.request("POST", preview, 422, json={**cmd, "targets": [b.third, b.third]}, headers=b.match)
    b.rev["document"] = fixed["document"]
    b.sync()
    b.request("GET", url, 412, headers=b.match)
    b.request("POST", preview, 412, headers=b.match, json=cmd)
    b.flags.sequence = frozenset()
    b.request("GET", url, 403, headers=b.match)
    b.request("POST", preview, 403, headers=b.match, json=cmd)
