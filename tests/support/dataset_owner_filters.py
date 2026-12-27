"""Owned owner-filter records for the REST route and the real web list."""

from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, update

from api.db.db_models import Knowledgebase, User, UserTenant
from tests.support.dataset_management_http import management_api as management_api


@pytest.fixture
def owner_catalog(management_api: dict[str, Any]) -> Iterator[dict[str, Any]]:
    env = management_api
    actor, shared, other = env["users"]
    member = uuid4().hex
    rows: list[dict[str, Any]] = []

    def add(tenant: str, title: str, permission: str = "me", *, author: str | None = None, status: str = "1") -> None:
        rows.append(
            {
                "id": uuid4().hex,
                "tenant_id": tenant,
                "created_by": author or tenant,
                "name": title,
                "permission": permission,
                "embd_id": "scratch",
                "parser_id": "naive",
                "status": status,
                "update_time": 1700000000000 + len(rows),
            }
        )

    # The shared owner never appears in the first 100 records, even though
    # their shared rows and the viewer's own contribution are visible.
    for i in range(24):
        add(shared, f"Team atlas {i:02d}", "team")
    add(shared, "Member notes", author=actor)
    add(shared, "Withdrawn atlas", "team", status="0")
    add(other, "Restricted atlas", "team")
    for i in range(203):
        add(actor, f"Personal index {i:03d}")

    ids = [row["id"] for row in rows]
    engine = env["engine"]
    with engine.begin() as db:
        db.execute(update(User).where(User.id == actor).values(nickname="Studio"))
        db.execute(update(User).where(User.id == shared).values(nickname="Research"))
        db.execute(UserTenant.__table__.insert().values(id=member, user_id=actor, tenant_id=shared, role="normal", invited_by=shared))
        db.execute(Knowledgebase.__table__.insert(), rows)
    try:
        with engine.connect() as reader:
            assert reader.scalar(select(func.count()).select_from(Knowledgebase).where(Knowledgebase.id.in_(ids))) == len(ids)
        yield {**env, "owner_member": member}
    finally:
        with engine.begin() as db:
            db.execute(delete(Knowledgebase).where(Knowledgebase.id.in_(ids)))
            db.execute(delete(UserTenant).where(UserTenant.id == member))
        with engine.connect() as reader:
            assert reader.scalar(select(Knowledgebase.id).where(Knowledgebase.id.in_(ids))) is None
            assert reader.scalar(select(UserTenant.id).where(UserTenant.id == member)) is None
