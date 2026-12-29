"""Catalog rows and filters over the registered HTTP API, PostgreSQL and Redis."""

from pathlib import Path
from typing import Any
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import CompilationTemplateGroup, UserCanvas, UserTenant
from tests.support.agent_tags import seed_agent, tags_http_api
from tests.support.database import scratch_database

GROUP = "compilation_template_group"


def test_catalog_interleaves_before_paging_and_never_shares_groups(tmp_path: Path) -> None:
    with scratch_database(tmp_path) as engine, tags_http_api(engine, tmp_path) as env:
        owner, team, stranger, _ = env["owners"]
        first = seed_agent(env, title="A%_ Quarter", tags="saved")
        shared = seed_agent(env, owner=1, title="Team", permission="team")
        pipeline = seed_agent(env, title="Flow", category="dataflow_canvas")
        seed_agent(env, owner=1, title="Secret")
        own = uuid4().hex
        membership = uuid4().hex
        with Session(engine) as db:
            db.add(UserTenant(id=membership, tenant_id=team, user_id=owner, invited_by=team, role="normal"))
            for tenant, key, name in ((owner, own, "A%_ Quarter"), (owner, first, "Twin"), (team, uuid4().hex, "Team secret")):
                db.add(CompilationTemplateGroup(id=key, tenant_id=tenant, name=name, description="Template", scope="file", templates=[{"prompt": "never-inline"}]))
            db.commit()
            for key, stamp in ((first, 10), (shared, 40), (pipeline, 20)):
                db.execute(sa.update(UserCanvas).where(UserCanvas.id == key).values(update_time=stamp, create_time=100 - stamp, canvas_type="kind"))
            for key, stamp in ((own, 30), (first, 10)):
                db.execute(sa.update(CompilationTemplateGroup).where(CompilationTemplateGroup.id == key).values(update_time=stamp, create_time=100 - stamp))
            db.commit()

        def get(**params: Any) -> dict[str, Any]:
            response = env["client"].get(env["base"] + "/api/v1/agents", params=params, timeout=30)
            assert response.status_code == 200 and "never-inline" not in response.text
            return response.json()

        def listing(**params: Any) -> list[dict[str, Any]]:
            body = get(**params)
            assert body["retcode"] == 0, body
            return body["data"]["canvas"]

        expected = [("agent", shared), (GROUP, own), ("agent", pipeline), ("agent", first), (GROUP, first)]
        pages = [get(page=index, page_size=1)["data"] for index in range(1, 7)]
        assert all(page["total"] == 5 for page in pages) and not pages[-1]["canvas"]
        assert [(item["type"], item["id"]) for page in pages for item in page["canvas"]] == expected
        assert [row["id"] for row in listing(orderby="create_time", desc=False)] == [key for _, key in expected]
        assert [row["id"] for row in listing(orderby="title", desc=False, keywords="%_ q")] == sorted([first, own])
        groups = listing(canvas_category=GROUP)
        assert [row["name"] for row in groups] == ["A%_ Quarter", "Twin"]
        for group in groups:
            assert group["template_count"] == 1 and group["scope"] == "file" and group["tenant_id"] == owner
            assert "templates" not in group and "release_time" not in group and "dsl" not in group
        assert {item["id"] for item in listing(canvas_category=f"dataflow_canvas,{GROUP}")} == {pipeline, first, own}
        assert [(row["type"], row["id"]) for row in listing(canvas_category="agent_canvas,dataflow_canvas")] == [item for item in expected if item[0] == "agent"]
        filtered = [get(owner_ids=f"{team},{owner}", page=index, page_size=1)["data"] for index in range(1, 7)]
        assert all(page["total"] == 5 for page in filtered) and not filtered[-1]["canvas"]
        assert [[(row["type"], row["id"]) for row in page["canvas"]] for page in filtered[:-1]] == [[item] for item in expected]
        assert [row["id"] for row in listing(owner_ids=team)] == [shared]
        assert listing(owner_ids=team, canvas_category=GROUP) == []
        assert [row["id"] for row in listing(tags="saved")] == [first]
        assert len(listing(canvas_type="kind")) == 3
        assert listing(canvas_category=GROUP, tags="saved") == []
        assert get(canvas_category=f"{GROUP},unknown")["retcode"] != 0
        assert get(owner_ids=stranger, canvas_category=GROUP)["retcode"] != 0

        with Session(engine) as db:
            db.execute(sa.update(UserTenant).where(UserTenant.id == membership).values(status="0"))
            db.commit()
            assert db.scalar(sa.select(sa.func.count()).select_from(CompilationTemplateGroup)) == 3
        assert shared not in [row["id"] for row in listing()]
        assert get(owner_ids=team)["retcode"] != 0
