"""Published proxy, variant and authentication boundaries for local automatic inspection."""

from typing import Any

import pytest

from api.db.services import studio_evidence
from api.media.studio_protocol import StudioError
from tests.integration.test_studio_arc import sequence
from tests.integration.test_studio_continuity import Reel
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources

pytestmark = pytest.mark.integration
Json = dict[str, Any]


def test_failed_analysis_can_recheck_complete_result_locally(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    b = Reel(image_http_api, monkeypatch)
    initial = studio_evidence.Candidate.inspect
    count = 0

    def once(self: studio_evidence.Candidate, space: str) -> Json:
        nonlocal count
        count += 1
        if count == 1:
            raise StudioError("media_offline", 409)
        return initial(self, space)

    monkeypatch.setattr(studio_evidence.Candidate, "inspect", once)
    plan = b.done(b.send("", b.prepare(sequence(b)), 202)["id"])
    batch = b.done(plan["trial_id"])
    assert batch["state"] == "complete"
    first, second, third = b.full(batch["id"])["shoots"]
    item = first["items"][0]
    assert item["inspection"]["status"] == "unavailable"
    for entry in (second, third):
        assert entry["items"][0]["inspection"]["status"] == "checked"
    base = b.path + "/shoots/" + first["id"] + "/variants/"
    b.request("POST", base + "0/check", 404, actor="other")
    b.request("POST", base + "1/check", 409)
    report = b.data("POST", base + "0/check")
    assert report["status"] == "checked" and report["frames"] == report["expected"] == first["scope"]["direction"]["end"]
    assert report["asset_id"] == item["asset_id"] and report["variant"] == 0
    assert b.full(batch["id"])["shoots"][0]["items"][0]["inspection"] == report
    path = base + "0/frame"
    params = {"at": 0, "proof": report["proxy_digest"]}
    b.request("GET", path, 404, actor="other", params=params)
    b.request("GET", path, 409, params={**params, "proof": "0" * 64})
    b.request("GET", path, 409, params={**params, "at": -1})
    b.request("GET", path, 409, params={**params, "at": report["frames"]})
    sample = b.request("GET", path, params=params)
    assert sample.content[:3] == bytes([255, 216, 255]) and sample.headers["content-type"] == "image/jpeg"
    assert not b.calls
    b.flags.sequence = frozenset()
    b.request("GET", path, 403, params=params)
    b.request("POST", base + "0/check", 403)
