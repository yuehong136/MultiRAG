"""Group selectors page through one tenant's saved templates."""

import sys
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from api.db.db_models import CompilationTemplateGroup as Group
from tests.support.agent_update_release import release_api as release_api


def test_compilation_group_pagination(release_api: dict[str, Any]) -> None:
    env = release_api
    tenant, other = env["owners"][:2]
    base = env["base"] + "/api/v1/compilation_template_groups"
    headers = {"Authorization": f"Bearer {env['jwts'][0]}"}
    marker = uuid4().hex
    ids = [uuid4().hex for _ in range(103)]

    def listed(**params: Any) -> dict[str, Any]:
        response = env["client"].get(base, headers=headers, params={"keywords": marker, **params}, timeout=30)
        assert response.status_code == 200 and response.json()["code"] == 0, response.text
        return response.json()["data"]

    def snapshot() -> list[str]:
        with Session(env["engine"]) as reader:
            return sorted(reader.scalars(select(Group.id).where(Group.id.in_(ids))))

    assert not snapshot()
    try:
        with Session(env["engine"]) as db:
            for i, key in enumerate(ids):
                group = Group(id=key, tenant_id=other if i == 102 else tenant, name=f"{marker}-{i:03}", scope="dataset" if i == 101 else "file", templates=[])
                db.add(group)
            db.commit()
        assert snapshot() == sorted(ids)
        first = listed()
        assert first == listed(page=1, page_size=30)
        assert first["total"] == 102 and len(first["groups"]) == 30
        assert listed(page=2) == listed(page=2, page_size=30)
        assert listed(page_size=1) == listed(page=1, page_size=1)
        query = {"scope": "file", "orderby": "name", "desc": "false", "page_size": 100}
        parts = [listed(page=i, **query) for i in (1, 2, 3)]
        assert all(part["total"] == 101 for part in parts)
        assert [len(part["groups"]) for part in parts] == [100, 1, 0]
        assert [item["id"] for part in parts for item in part["groups"]] == ids[:101]
        assert [item["id"] for item in listed(scope="dataset")["groups"]] == [ids[101]]
        assert listed(keywords=marker + "-102") == {"total": 0, "groups": []}
        for query_string in (
            "page=1&page=1",
            "page_size=2&page_size=3",
            "page=",
            "page_size=",
            "page=0",
            "page_size=0",
            "page=-1",
            "page_size=-1",
            "page=1.0",
            "page_size=1e1",
            "page=bad",
            "page_size=101",
            f"page={sys.maxsize // 2 + 1}&page_size=2",
            f"page={sys.maxsize + 1}&page_size=1",
        ):
            rejected = env["client"].get(f"{base}?{query_string}", headers=headers, timeout=30)
            assert rejected.status_code == 422, (query_string, rejected.text)
        denied = env["client"].get(base, headers={"Authorization": None}, timeout=30)
        assert denied.status_code in (401, 403)
        assert snapshot() == sorted(ids)
    finally:
        with env["engine"].begin() as db:
            db.execute(delete(Group).where(Group.id.in_(ids)))
        assert not snapshot()
