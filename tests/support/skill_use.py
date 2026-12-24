"""Grants and calls of the skill-use HTTP contract."""

from typing import Any

import pytest
import requests

from common.app_config import get_app_config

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
