"""Real HTTP, tenant authorization, version rollover and both storage contracts."""

import io
import json
from typing import Any
from zipfile import ZipFile

import pytest
import requests

from common.app_config import get_app_config
from tests.integration.test_studio_skills import Lab
from tests.support.skills_http import bootstrapped_engine as bootstrapped_engine
from tests.support.skills_http import image_http_api as image_http_api
from tests.support.skills_http import image_http_database as image_http_database
from tests.support.skills_http import image_resources as image_resources
from tests.support.skills_http import install, skill_complete, skill_request
from tests.support.skills_http import skill_http as skill_http

pytestmark = pytest.mark.integration
Json = dict[str, Any]


def grant(env: Json, patch: pytest.MonkeyPatch) -> None:
    flags = get_app_config().skill_use
    for name in ("discovery", "activation", "suggest"):
        patch.setattr(flags, name, frozenset([env["ids"]["owner"], env["ids"]["other"]]))


def call(env: Json, url: str, status: int = 200, role: str = "owner", method: str = "POST", **kw: Any) -> Json:
    auth = role if role == env.get("skill_api_token") else env["tokens"][role]
    response = requests.request(method, env["base"] + "/api/v1" + url, headers={"Authorization": "Bearer " + auth}, timeout=30, **kw)
    assert response.status_code == status, (response.status_code, response.text[:400])
    if url.startswith("/skill-use/"):
        assert response.headers.get("X-Skills-Protocol") is None
    data: Json = response.json()["data"]
    return data


def test_active_package_only_and_selected_files(skill_http: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    env = skill_http
    assert not call(env, "/skill-use/options", method="GET")["enabled"]
    grant(env, monkeypatch)
    space = skill_request(env, "POST", "/spaces", body={"name": "Storyboard"})
    buf = io.BytesIO()
    with ZipFile(buf, "w") as pack:
        pack.writestr("SKILL.md", "---\nname: orange\ndescription: star compass\ndisable-model-invocation: true\n---\nGuidance")
        pack.writestr("references/frames.md", "Protect the original title.")
        pack.writestr("scripts/run.py", "private script")
    sid = space["id"]
    res = skill_request(
        env,
        "POST",
        f"/spaces/{sid}/versions",
        data={"manifest": json.dumps({"name": "orange", "version": "1.0.0", "activate": True})},
        files={"archive": ("skill.zip", buf.getvalue(), "application/zip")},
        key="install-1.0.0",
        expected=202,
    )
    done = skill_complete(env, res)["result"]
    options = call(env, "/skill-use/options", method="GET")
    assert any(row["id"] == sid and row["provider"] == "assets" for row in options["spaces"])
    query = {"host": "agent", "provider": "assets", "query": "orange"}
    assert not call(env, "/skill-use/discover", role="other", json=query)["items"]
    assert not call(env, "/skill-use/discover", json={**query, "implicit": True})["items"]
    found = call(env, "/skill-use/discover", json=query)["items"][0]
    assert "Guidance" not in str(found) and found["address"]["skill_id"] == done["skill_id"]
    params = {"address": found["address"], "host": "agent"}
    call(env, "/skill-use/preview", 404, role="other", json=params)
    call(env, "/skill-use/preview", 403, role=env["skill_api_token"], json=params)
    call(env, "/skill-use/preview", 403, json={**params, "implicit": True})
    got = call(env, "/skill-use/preview", json=params)
    assert not got["automatic"] and not got["can_render"] and "Guidance" in str(got)
    assert not got["context"]["references"] and "Protect" not in str(got) and "private script" not in str(got)
    assert len(got["pin"]["digest"]) == 64 and got["pin"]["version_id"] == done["version_id"]
    params.update(host="studio", expected=got["pin"], files=["references/frames.md"])
    assert call(env, "/skill-use/preview", json=params)["context"]["references"][0]["text"] == "Protect the original title."
    call(env, "/skill-use/preview", 422, json={**params, "files": ["scripts/run.py"]})
    skill_complete(env, install(env, sid, "2.0.0", activate=False))
    assert call(env, "/skill-use/preview", json=params)["pin"] == got["pin"]
    skill_complete(env, install(env, sid, "3.0.0"))
    assert call(env, "/skill-use/preview", 409, json=params)["error_code"] == "SKILL_CHANGED"


def test_directory_pin_and_host_policy(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    env = image_http_api
    grant(env, monkeypatch)
    space = call(env, "/skill-core/spaces", json={"name": "Cut"})
    query = {"host": "chat", "provider": "core", "query": "sunset"}
    call(env, "/skill-use/discover", 422, json=query)
    query["space_id"] = space["id"]

    def mkdir(parent: str, name: str) -> str:
        return str(call(env, "/files", json={"parent_id": parent, "name": name, "type": "folder"})["id"])

    root = mkdir(space["folder_id"], "sunset")

    def upload(version: str) -> str:
        vid = mkdir(root, version)
        call(
            env,
            "/files",
            data={"parent_id": vid},
            files=[
                ("file", ("SKILL.md", b"---\nname: sunset\ndescription: evening\n---\nMethod", "text/markdown")),
                ("file", ("references/rules.md", "朝向".encode(), "text/markdown")),
                ("file", ("agents/openai.yaml", b"policy:\n  allow_implicit_invocation: false", "text/plain")),
            ],
        )
        return vid

    first = upload("2.1.0")
    upload("1.0.0")
    found = call(env, "/skill-use/discover", json=query)["items"][0]
    assert not call(env, "/skill-use/discover", json={**query, "implicit": True})["items"]
    request = {"host": "chat", "address": found["address"], "files": ["references/rules.md"]}
    got = call(env, "/skill-use/preview", json=request)
    assert got["pin"]["version_id"] == first and not got["automatic"]
    assert "朝向" in str(got["context"])
    call(env, "/skill-use/preview", 404, role="other", json=request)
    call(env, "/files", data={"parent_id": first}, files=[("file", ("references/other.txt", b"updated", "text/plain"))])
    call(env, "/skill-use/preview", 409, json={**request, "expected": got["pin"]})
    update = call(env, "/skill-use/preview", json=request)["pin"]
    assert update["digest"] != got["pin"]["digest"]
    upload("3.0.0")
    call(env, "/skill-use/preview", 409, json={**request, "expected": update})


def test_native_recipe_maps_to_exact_edition_without_binding(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    env = image_http_api
    lab = Lab(env, monkeypatch)
    grant(env, monkeypatch)
    item = lab.put(lab.body)
    query = {"host": "agent", "provider": "studio", "query": "小幅推进", "implicit": True}
    found = call(env, "/skill-use/discover", json=query)["items"][0]
    assert found["address"] == {"provider": "studio", "space_id": item["series_id"], "skill_id": item["id"]}
    options = {"host": "agent", "address": found["address"]}
    got = call(env, "/skill-use/preview", json=options)
    assert got["can_render"] and got["context"]["operation"] == lab.body["package"]["recipe"]
    assert "binding" not in str(got)
    other = call(env, "/skill-use/preview", json={**options, "host": "studio", "expected": got["pin"]})
    assert got["pin"] == other["pin"]
    call(env, "/skill-use/preview", 404, role="other", json=options)
    lab.put({**lab.body, "package": {**lab.body["package"], "title": "改名"}}, item)
    call(env, "/skill-use/preview", 404, json={**options, "expected": got["pin"]})
