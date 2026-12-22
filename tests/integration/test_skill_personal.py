"""Keep a personal skill sample out of API key and MCP requests, including receipts."""

from typing import Any

import pytest
import requests

from tests.integration.test_skill_use import call, grant
from tests.support.skills_http import bootstrapped_engine as bootstrapped_engine
from tests.support.skills_http import image_http_api as image_http_api
from tests.support.skills_http import image_http_database as image_http_database
from tests.support.skills_http import image_resources as image_resources
from tests.support.skills_http import install, skill_complete, skill_request
from tests.support.skills_http import skill_http as skill_http

pytestmark = pytest.mark.integration


def test_personal_excludes_key_in_lists_files_mutations_and_receipts(skill_http: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = skill_http
    grant(env, monkeypatch)
    key = env["skill_api_token"]
    body = {"name": "Personal instructions", "session_only": True}
    assert skill_request(env, "GET", "/capabilities")["session_spaces"]
    assert not skill_request(env, "GET", "/capabilities", token=key)["session_spaces"]
    skill_request(env, "POST", "/spaces", body=body, token=key, expected=403)
    private = skill_request(env, "POST", "/spaces", body=body)
    assert private["session_only"]
    sid = private["id"]
    base = "/spaces/" + sid
    shared = skill_request(env, "POST", "/spaces", body={"name": "API available"}, token=key)
    assert not shared.get("session_only")
    for prefix in ("/skills", "/skill-assets"):
        result = call(env, prefix + "/spaces", role=key, method="GET")
        assert result["total"] == 1 and result["spaces"] == [shared]
        assert call(env, prefix + "/spaces?keywords=Personal", role=key, method="GET")["total"] == 0
        call(env, prefix + base, 404, role=key, method="GET")
        assert call(env, prefix + base, method="GET")["session_only"]
    assert skill_request(env, "PATCH", base, body={"description": "private test", "revision": private["revision"]})["session_only"]
    skill_request(env, "PATCH", base, body={"session_only": False, "revision": private["revision"] + 1}, expected=422)
    # Files API may neither expose nor remove this managed folder.
    for token in (key, env["tokens"]["owner"]):
        denied = requests.delete(env["base"] + "/api/v1/files", headers={"Authorization": "Bearer " + token}, json={"ids": [private["root_folder_id"]]}, timeout=15)
        assert denied.status_code in {401, 403} or denied.json()["code"] != 0
    op = install(env, sid, "1.0.0")
    completed = skill_complete(env, op)
    done = completed["result"]
    assert completed["installation"] == {
        "skill_id": done["skill_id"],
        "space_id": sid,
        "name": "orange",
        "active": True,
        "index_state": "unindexed",
        "version_id": done["version_id"],
        "version": "1.0.0",
    }
    next_op = install(env, sid, "2.0.0", activate=False)
    newer = skill_complete(env, next_op)
    assert newer["installation"]["active"] is False and newer["installation"]["version_id"] == newer["resource_id"]
    assert newer["resource_id"] != completed["resource_id"]
    deleted_version = skill_request(env, "DELETE", base + "/versions/" + newer["resource_id"], key="remove-version", expected=202)
    skill_complete(env, deleted_version)
    after = skill_request(env, "GET", "/operations/" + next_op["operation_id"])
    assert after["state"] == "succeeded" and "installation" not in after
    v = base + "/versions/" + done["version_id"]
    s = base + "/skills/" + done["skill_id"]
    query = {"host": "agent", "provider": "assets", "query": "orange"}
    hit = call(env, "/skill-use/discover", json=query)["items"][0]
    assert hit["address"]["space_id"] == sid
    assert call(env, "/skill-use/preview", json={"address": hit["address"], "host": "agent"})["pin"]["version_id"] == done["version_id"]
    call(env, "/skill-use/discover", status=403, role=key, json=query)
    for token in (env["tokens"]["other"], key):
        for part in (base, base + "/skills", base + "/config", s, v + "/files", v + "/file?path=SKILL.md", v + "/download", "/operations/" + op["operation_id"]):
            assert skill_request(env, "GET", part, token=token, expected=404)["error_code"] == "NOT_FOUND"
    for method, path, data in (
        ("DELETE", base, None),
        ("PATCH", base, {"name": "invisible", "revision": 1}),
        ("DELETE", s, None),
        ("DELETE", v, None),
        ("POST", base + "/search", {"query": "orange", "mode": "keyword"}),
        ("POST", base + "/reindex", None),
        ("POST", "/operations/" + op["operation_id"] + "/retry", None),
    ):
        skill_request(env, method, path, body=data, key="sdk-blocked", token=key, expected=404)
    attempt = skill_request(env, "POST", "/spaces/delete", body={"ids": [sid]}, key="sdk-batch", token=key, expected=202)
    assert skill_complete(env, attempt, state="failed")["result"]["items"][0]["error_code"] == "NOT_FOUND"
    assert skill_request(env, "GET", v + "/download")
    # Authorization on retries and idempotent replays survives cleanup of the root.
    deletion = skill_request(env, "POST", "/spaces/delete", body={"ids": [shared["id"], sid]}, key="batch", expected=202)
    skill_complete(env, deletion)
    assert "installation" not in skill_request(env, "GET", "/operations/" + op["operation_id"])
    for saved in (op, deletion):
        skill_request(env, "GET", "/operations/" + saved["operation_id"], token=key, expected=404)
    skill_request(env, "POST", "/spaces/delete", body={"ids": [shared["id"], sid]}, key="batch", token=key, expected=404)
    assert skill_request(env, "POST", "/spaces/delete", body={"ids": [shared["id"], sid]}, key="batch", expected=202) == {**deletion, "state": "succeeded"}
