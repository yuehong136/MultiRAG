"""Real session authentication and daily API aggregation on disposable PostgreSQL."""

import asyncio
import sys
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from api.db.db_models import API4Conversation, Dialog, Tenant, User, UserCanvas, UserTenant, get_async_db
from common import resources
from common.constants import RetCode
from tests.support.database import scratch_database
from tests.support.resource_journal import ResourceJournal


def test_session_stats_owned_chats_and_single_readable_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(resources._state, "secret_key", uuid4().hex)
    from api.apps import create_session_token
    from api.apps.restful_apis import stats_api

    owner, member, invite, disabled, stranger = identities = [uuid4().hex for _ in range(5)]
    chat, foreign_chat, shared, private = [uuid4().hex for _ in range(4)]
    marker = "session:" + uuid4().hex
    first = datetime(2026, 10, 20, 23, 59, 59, 900000)
    second = datetime(2026, 10, 21)
    rows = [
        (chat, None, owner, 1000, 0, first),
        (chat, "dialog", member, 1000, 2, second),
        (chat, "none", member, 1000, 2, second),
        (chat, "", member, 1000, 2, second),
        (chat, "agent", stranger, 9000, 1, second),
        (foreign_chat, "dialog", stranger, 9000, 1, second),
        (shared, "agent", owner, 2000, 2, first),
        (shared, "dialog", owner, 9000, 1, first),
        (private, "agent", owner, 9000, 1, first),
    ]
    with scratch_database(tmp_path) as engine:
        journal = ResourceJournal("system API stats")
        journal.event("reserve-stats", database=engine.url.database, users=identities, dialogs=[chat, foreign_chat], canvases=[shared, private])
        with Session(engine) as db:
            for user_id in identities:
                db.add(User(id=user_id, email=f"{user_id}@stats.invalid", nickname="stats", password="unused", access_token=marker))
                db.add(Tenant(id=user_id, name="Stats", llm_id="", embd_id="", asr_id="", img2txt_id="", parser_ids="naive"))
                db.add(UserTenant(id=uuid4().hex, user_id=user_id, tenant_id=user_id, role="owner", invited_by=user_id))
            for user_id, role, status in ((member, "normal", "1"), (invite, "invite", "1"), (disabled, "normal", "0")):
                db.add(UserTenant(id=uuid4().hex, user_id=user_id, tenant_id=owner, role=role, status=status, invited_by=owner))
            db.add_all([Dialog(id=chat, tenant_id=owner, llm_id=""), Dialog(id=foreign_chat, tenant_id=stranger, llm_id="")])
            db.add_all([UserCanvas(id=shared, user_id=owner, permission="team"), UserCanvas(id=private, user_id=owner, permission="me")])
            for resource, source, actor, tokens, duration, timestamp in rows:
                db.execute(
                    insert(API4Conversation).values(id=uuid4().hex, dialog_id=resource, user_id=actor, source=source, tokens=tokens, duration=duration, round=2, thumb_up=1, create_date=timestamp)
                )
            db.commit()

        async_engine = create_async_engine(engine.url)
        sessions = async_sessionmaker(async_engine, expire_on_commit=False)

        async def session() -> AsyncIterator[AsyncSession]:
            async with sessions() as current:
                yield current

        app = FastAPI()
        app.include_router(stats_api.router, prefix="/api/v1")
        app.dependency_overrides[get_async_db] = session
        options = {"loop_factory": asyncio.SelectorEventLoop} if sys.platform == "win32" else {}
        with TestClient(app, backend_options=options) as client:
            path = "/api/v1/system/stats"
            try:
                assert client.get(path).status_code == 401

                def stats(user_id: str, query: str) -> dict[str, Any]:
                    token = create_session_token(user_id, marker=marker)
                    response = client.get(path + "?" + query, headers={"Authorization": "Bearer " + token})
                    assert response.status_code == 200, response.text
                    return response.json()

                dates = "from_date=2026-10-20&to_date=2026-10-21"
                data = stats(owner, dates)["data"]
                assert data == {
                    "pv": [["2026-10-20", 1], ["2026-10-21", 3]],
                    "uv": [["2026-10-20", 1], ["2026-10-21", 1]],
                    "speed": [["2026-10-20", 0], ["2026-10-21", 500]],
                    "tokens": [["2026-10-20", 1], ["2026-10-21", 3]],
                    "round": [["2026-10-20", 2], ["2026-10-21", 2]],
                    "thumb_up": [["2026-10-20", 1], ["2026-10-21", 3]],
                }
                assert stats(owner, "from_date=2026-10-20&to_date=2026-10-20")["data"]["pv"] == [["2026-10-20", 1]]
                assert stats(owner, "from_date=2026-10-20&to_date=2026-10-21T08:00:00%2B08:00")["data"]["pv"] == [["2026-10-20", 1]]
                assert stats(member, dates)["data"] == {key: [] for key in data}
                for caller in (owner, member):
                    assert stats(caller, dates + "&canvas_id=" + shared)["data"]["tokens"] == [["2026-10-20", 2]]
                for caller, canvas in ((invite, shared), (disabled, shared), (stranger, shared), (member, private), (owner, uuid4().hex)):
                    denied = stats(caller, dates + "&canvas_id=" + canvas)
                    assert denied["retcode"] == RetCode.AUTHENTICATION_ERROR and not denied.get("data")
                for invalid in ("from_date=bad", "from_date=2026-10-22&to_date=2026-10-20", "canvas_id=", "canvas_id=a&canvas_id=b", dates + "&to_date=2026-10-22"):
                    assert stats(owner, invalid)["retcode"] == RetCode.ARGUMENT_ERROR
            finally:
                assert client.portal is not None
                client.portal.call(async_engine.dispose)

        with Session(engine) as reader:
            assert reader.scalar(select(func.count()).select_from(API4Conversation).where(API4Conversation.dialog_id.in_([chat, foreign_chat, shared, private]))) == len(rows)
