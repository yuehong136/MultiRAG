"""Persist avatar edits without losing saved search options."""

from typing import Any
from uuid import uuid4

import requests
import sqlalchemy as sa

from api.db.db_models import Search
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api


def test_search_avatar_patch_roundtrip(runtime_upload_api: dict[str, Any]) -> None:
    env = runtime_upload_api
    owner, search_id = env["owners"][0], uuid4().hex
    url = f"{env['base']}/api/v1/searches/{search_id}"
    avatar = "data:image/png;base64,iVBORw0KGgo="
    with env["engine"].begin() as conn:
        conn.execute(sa.insert(Search).values(id=search_id, tenant_id=owner, created_by=owner, name="search", search_config={"top_k": 11}))
    try:
        for token, patch, expected in [
            (env["jwt"], {"avatar": avatar}, avatar),
            (env["api_key"], {"avatar": "foreign"}, avatar),
            (env["jwt"], {}, avatar),
            (env["jwt"], {"avatar": ""}, ""),
        ]:
            response = requests.put(url, headers={"Authorization": "Bearer " + token}, json={"name": "search", "search_config": {}, **patch}, timeout=15)
            assert response.status_code == 200
            body = response.json()
            if token == env["jwt"]:
                assert body["code"] == 0 and body["data"]["avatar"] == expected
            else:
                assert body["code"] != 0
            with env["engine"].connect() as conn:
                row = conn.execute(sa.select(Search.avatar, Search.search_config).where(Search.id == search_id)).one()
                assert row == (expected, {"top_k": 11})
    finally:
        with env["engine"].begin() as conn:
            conn.execute(sa.delete(Search).where(Search.id == search_id))
        with env["engine"].connect() as conn:
            assert conn.scalar(sa.select(Search.id).where(Search.id == search_id)) is None
