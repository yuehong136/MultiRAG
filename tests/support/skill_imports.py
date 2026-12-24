"""A private skill space driven through session HTTP and the real asset queue."""

import json
from typing import Any

import pytest
import requests

from common.app_config import get_app_config
from tests.support.skills_http import skill_complete, skill_request

Json = dict[str, Any]


class Studio:
    def __init__(self, env: Json, patch: pytest.MonkeyPatch) -> None:
        self.env = env
        self.flags = get_app_config().skill_use
        self.tenant = env["ids"]["owner"]
        self.patch = patch
        self.id = skill_request(env, "POST", "/spaces", body={"name": "Private skills"})["id"]
        self.base = "/spaces/" + self.id

    def enable(self) -> None:
        for flag in ("discovery", "activation", "imports", "suggest"):
            self.patch.setattr(self.flags, flag, frozenset([self.tenant, self.env["ids"]["other"]]))

    def request(self, suffix: str, source: Json | None = None, files: list[bytes] | None = None, *, key: str = "", role: str = "owner", status: int = 200) -> Json:
        token = self.env["skill_api_token"] if role == "key" else self.env["tokens"][role]
        headers = {"Authorization": "Bearer " + token}
        if key:
            headers["Idempotency-Key"] = key
        parts: list[Any] = [("source", (None, json.dumps(source)))] if source else []
        for data in files or []:
            parts.append(("file", ("upload", data)))
        r = requests.request("POST" if source else "GET", self.env["base"] + "/api/v1/skill-assets" + self.base + suffix, headers=headers, files=parts, timeout=60)
        assert r.status_code == status, (r.status_code, r.text[:180])
        assert "no-store" in r.headers["Cache-Control"] and r.headers["X-Skills-Protocol"] == "multirag-assets-v1"
        return r.json()["data"]

    def activate(self, result: Json, key: str, active: bool = True) -> None:
        url = self.base + "/skills/" + result["skill_id"]
        skill = skill_request(self.env, "GET", url)["skill"]
        body = {"version_id": result["version_id"] if active else None, "revision": skill["revision"]}
        op = skill_request(self.env, "PUT", url + "/active-version", body=body, key=key, expected=202)
        skill_complete(self.env, op)
        assert skill_request(self.env, "GET", url)["skill"]["active_version_id"] == body["version_id"]

    def discover(self) -> list[Json]:
        body = {"host": "agent", "provider": "assets", "space_id": self.id, "query": ""}
        r = requests.post(self.env["base"] + "/api/v1/skill-use/discover", headers={"Authorization": "Bearer " + self.env["tokens"]["owner"]}, json=body, timeout=30)
        assert r.status_code == 200
        return r.json()["data"]["items"]


def pinned(spec: Json, report: Json) -> Json:
    return {**spec, "revision": report["revision"], "root": report["selected"], "expected": report["review"]["receipt"]}
