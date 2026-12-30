"""Catalog and conversation pages over a real HTTP session and a committed SQL snapshot."""

from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db import UserTenantRole
from api.db.db_models import API4Conversation, UserCanvas
from tests.support.agent_update_release import join_member
from tests.support.agent_update_release import release_api as release_api


def test_agent_catalog_and_session_windows(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = release_api
    owner, member, outsider = env["owners"]
    join_member(env, monkeypatch, 1, UserTenantRole.NORMAL)
    agent = uuid4().hex
    with Session(env["engine"]) as db:
        for index in range(101):
            canvas_id = uuid4().hex if index else agent
            db.add(UserCanvas(id=canvas_id, user_id=owner, permission="team", title=f"Catalog {index:03d}", tags="visible"))
            db.add(API4Conversation(id=uuid4().hex, dialog_id=agent, user_id=owner, source="agent", name=f"Run {index:03d}", message=[]))
        db.add(UserCanvas(id=uuid4().hex, user_id=owner, permission="me", title="Catalog private", tags="visible"))
        db.add(UserCanvas(id=uuid4().hex, user_id=outsider, permission="team", title="Catalog other", tags="visible"))
        db.add(API4Conversation(id=uuid4().hex, dialog_id=agent, user_id=owner, source="dialog", name="Not a run", message=[]))
        db.commit()

    with Session(env["engine"]) as reader:
        catalog = list(reader.scalars(select(UserCanvas.id).where(UserCanvas.user_id == owner, UserCanvas.permission == "team").order_by(UserCanvas.id)))
        sessions = list(reader.scalars(select(API4Conversation.id).where(API4Conversation.dialog_id == agent, API4Conversation.source == "agent").order_by(API4Conversation.id)))
    assert len(catalog) == len(sessions) == 101
    member_header = {"Authorization": "Bearer " + env["jwts"][1]}
    base = env["base"] + "/api/v1/agents"
    for endpoint, headers, filters, resource, expected in [
        (base, member_header, {"owner_ids": owner, "tags": "visible"}, "canvas", catalog),
        (base, member_header, {"keywords": "Catalog"}, "canvas", catalog),
        (f"{base}/{agent}/sessions", {}, {"dsl": "false"}, "sessions", sessions),
    ]:
        params = {**filters, "orderby": "id", "desc": "false"}
        for window, ids in [({}, expected[:30]), ({"page": 2}, expected[30:60]), ({"page_size": 100}, expected[:100]), ({"page": 2, "page_size": 100}, expected[100:])]:
            response = env["client"].get(endpoint, params={**params, **window}, headers=headers, timeout=30)
            assert response.status_code == 200, response.text
            body = response.json()
            if resource == "sessions":
                assert set(body) == {"code", "message", "data", "total"}
                assert body["code"] == 0 and body["message"] == "success"
                assert body["total"] == len(expected)
                rows = body["data"]
            else:
                assert body["retcode"] == 0, response.text
                assert body["data"]["total"] == len(expected)
                rows = body["data"]["canvas"]
            assert [row["id"] for row in rows] == ids
        for query in ("page=", "page=0", "page=-1", "page=1.0", "page_size=0", "page_size=101", "page=1&page=2", "page_size=1&page_size=1", "page=9223372036854775807&page_size=2"):
            response = env["client"].get(f"{endpoint}?{query}", headers=headers, timeout=30)
            assert response.status_code == 422, (query, response.text)
    denied = env["client"].get(base, params={"owner_ids": outsider}, headers=member_header, timeout=30)
    assert denied.json()["retcode"] != 0 and denied.json()["data"] is False
