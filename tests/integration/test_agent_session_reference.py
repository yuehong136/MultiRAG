"""Real owner-scoped history reads and continuation of older reference shapes."""

import copy
from typing import Any
from uuid import uuid4

import pytest
import uvicorn  # noqa: F401 -- load the server before legacy Canvas asyncio compatibility
from sqlalchemy.orm import Session

from agent.component.message import Message
from api.db.db_models import API4Conversation
from tests.support.agent_update_release import message_dsl
from tests.support.agent_update_release import release_api as release_api
from tests.support.resource_journal import ResourceJournal


def create_session(env: dict[str, Any]) -> tuple[str, str]:
    url = env["base"] + "/api/v1/agents"
    agent = env["client"].post(url, json={"title": "References", "dsl": message_dsl("Current [ID:7]")}, timeout=30).json()
    assert agent["retcode"] == 0
    agent_id = agent["data"]["id"]
    session = env["client"].post(f"{url}/{agent_id}/sessions", json={"name": "Current"}, timeout=30).json()
    assert session["retcode"] == 0
    return agent_id, session["data"]["id"]


@pytest.mark.parametrize("shape", ["single", "legacy", "map", "short", "invalid", "extra"])
def test_continuation_preserves_reference_slots(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch, shape: str) -> None:
    env = release_api
    agent, session = create_session(env)
    first = {"chunks": [None, {"chunk_id": "first", "citation_id": 9}]}
    second = {"chunks": {"7": {"chunk_id": "second"}}}
    current = {"chunks": {"7": {"chunk_id": "current"}}}
    packages: dict[str, Any] = {
        "single": first,
        "legacy": {"reference": first["chunks"]},
        "map": {"10": second, "2": first},
        "short": [first],
        "invalid": {"bad": second},
        "extra": [first, second, current],
    }
    messages = [{"role": role, "content": role} for role in ("assistant", "user", "tool", "assistant", "user", "assistant")]
    with Session(env["engine"]) as writer:
        row = writer.get(API4Conversation, session)
        assert row is not None
        row.message = messages
        row.reference = packages[shape]
        writer.commit()

    calls = []
    invoke = Message._invoke_async

    async def produce(self: Message, **kwargs: Any) -> None:
        calls.append(self._id)
        await invoke(self, **kwargs)
        self._canvas.retrieval.append(copy.deepcopy(current))

    monkeypatch.setattr(Message, "_invoke_async", produce)
    url = env["base"] + "/api/v1/agents"
    request = {"agent_id": agent, "session_id": session, "query": "continue", "stream": False}
    answer = env["client"].post(url + "/chat/completions", json=request, timeout=30).json()
    with Session(env["engine"]) as reader:
        saved = reader.get(API4Conversation, session)
        assert saved is not None
        if shape in {"invalid", "extra"}:
            assert answer["retcode"] != 0 and answer["data"] is False
            assert not calls and saved.reference == packages[shape]
            assert saved.message[:-1] == messages and saved.message[-1]["role"] == "user"
            assert "Invalid stored Agent references" in saved.errors
            return
        assert answer["retcode"] == 0 and calls == ["Message:answer"]
        assert saved.reference == [packages["legacy"] if shape == "legacy" else first, second if shape == "map" else {}, current]
    path = f"{url}/{agent}/sessions"
    for result in [env["client"].get(path + "/" + session, timeout=30).json()["data"], env["client"].get(path, timeout=30).json()["data"][0]]:
        turns = result["messages"]
        assert "reference" not in turns[0] and "reference" not in turns[2]
        assert [(item["id"], item["citation_id"]) for item in turns[3]["reference"]] == [("first", "9")]
        assert [item["id"] for item in turns[5]["reference"]] == (["second"] if shape == "map" else [])
        assert [(item["id"], item["citation_id"]) for item in turns[-1]["reference"]] == [("current", "7")]


def test_history_filters_source_before_count_and_pagination(release_api: dict[str, Any]) -> None:
    env = release_api
    agent, session = create_session(env)
    owner = env["owners"][0]
    other = uuid4().hex
    ResourceJournal("agent-source").event("reserve-row", database=env["engine"].url.database, session=other)
    with Session(env["engine"]) as db:
        db.add(API4Conversation(id=other, dialog_id=agent, user_id=owner, exp_user_id=owner, name="A different source", source="dialog", message=[], reference=[{"chunks": ["hidden"]}]))
        db.commit()
    path = f"{env['base']}/api/v1/agents/{agent}/sessions"
    for params in [{"orderby": "name", "desc": False, "page_size": 1}, {"user_id": owner}, {"id": session}, {"keywords": session.upper()}, {"keywords": "CuRrEnT"}]:
        body = env["client"].get(path, params=params, timeout=30).json()
        assert set(body) == {"code", "message", "data", "total"} and body["code"] == 0 and body["total"] == 1
        assert [row["id"] for row in body["data"]] == [session]
    for params in [{"id": other}, {"keywords": "different source"}, {"keywords": "[ID:7]"}]:
        empty = env["client"].get(path, params=params, timeout=30).json()
        assert empty["code"] == 0 and empty["total"] == 0 and empty["data"] == []
    for params in [{"exp_user_id": owner}, {"orderby": "source"}, {"keywords": ["a", "b"]}, {"from_date": "not-a-date"}, {"from_date": "2026-05-16", "to_date": "2026-05-15"}]:
        denied_filter = env["client"].get(path, params=params, timeout=30).json()
        assert denied_filter["retcode"] != 0 and not denied_filter.get("data")
    assert env["client"].get(path + "/" + other, timeout=30).json()["retcode"] != 0
    for endpoint in (path, path + "/" + session):
        denied = env["client"].get(endpoint, headers={"Authorization": "Bearer " + env["foreign_jwt"]}, timeout=30)
        assert denied.json()["retcode"] != 0 and "Current" not in denied.text
    with Session(env["engine"]) as reader:
        assert reader.get(API4Conversation, other).reference == [{"chunks": ["hidden"]}]
