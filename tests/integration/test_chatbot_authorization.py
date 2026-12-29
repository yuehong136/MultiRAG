"""Beta chatbot HTTP authorization with real SQL and independent state readback."""

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack
from typing import Any
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import API4Conversation, APIToken, Dialog, Tenant
from api.db.services import conversation_service
from common.constants import RetCode
from tests.support.agent_update_release import release_api as release_api


@pytest.fixture
def bots(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    env = release_api
    owner, foreign, inactive = env["owners"]
    dialogs = {name: uuid4().hex for name in ["owned", "other", "foreign", "deleted", "missing"]}
    sessions = {name: uuid4().hex for name in ["owned", "other", "foreign", "wrong_owner", "unbound", "missing"]}
    beta = {name: uuid4().hex for name in ["owned", "foreign", "inactive", "orphan", "ambiguous"]}
    calls: list[str] = []
    trace_calls: list[dict[str, Any]] = []

    async def answer(dialog: Dialog, messages: list[dict[str, Any]], db: Any, stream: bool, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        calls.append(dialog.id)
        trace_calls.append(dict(kwargs))
        yield {"answer": "controlled answer", "reference": {}}

    monkeypatch.setattr(conversation_service, "async_chat", answer)
    with ExitStack() as cleanup:

        def remove_rows() -> None:
            with Session(env["engine"]) as db:
                db.execute(sa.delete(API4Conversation).where(API4Conversation.dialog_id.in_(list(dialogs.values()))))
                db.execute(sa.delete(Dialog).where(Dialog.id.in_(list(dialogs.values()))))
                db.execute(sa.delete(APIToken).where(APIToken.beta.in_(list(beta.values()))))
                db.commit()
            with Session(env["engine"]) as db:
                assert db.scalar(sa.select(sa.func.count()).select_from(API4Conversation).where(API4Conversation.dialog_id.in_(list(dialogs.values())))) == 0
                assert db.scalar(sa.select(sa.func.count()).select_from(Dialog).where(Dialog.id.in_(list(dialogs.values())))) == 0
                assert db.scalar(sa.select(sa.func.count()).select_from(APIToken).where(APIToken.beta.in_(list(beta.values())))) == 0

        cleanup.callback(remove_rows)
        with Session(env["engine"]) as db:
            db.execute(sa.update(Tenant).where(Tenant.id == inactive).values(status="0"))
            for name, tenant in [("owned", owner), ("foreign", foreign), ("inactive", inactive), ("orphan", uuid4().hex), ("ambiguous", owner), ("ambiguous", foreign)]:
                db.add(APIToken(tenant_id=tenant, token=uuid4().hex, beta=beta[name], name="chatbot-test"))
            for name in ["owned", "other", "foreign", "deleted"]:
                db.add(
                    Dialog(
                        id=dialogs[name],
                        tenant_id=foreign if name == "foreign" else owner,
                        name=name,
                        icon="avatar",
                        llm_id="",
                        prompt_config={"prologue": "Hello", "tavily_api_key": "configured"},
                        status="0" if name == "deleted" else "1",
                    )
                )
            for name in ["owned", "other", "foreign", "wrong_owner", "unbound"]:
                dialog = dialogs[name] if name in {"other", "foreign"} else dialogs["owned"]
                actor = "" if name == "unbound" else foreign if name in {"foreign", "wrong_owner"} else owner
                db.add(API4Conversation(id=sessions[name], dialog_id=dialog, user_id=actor, message=[{"role": "assistant", "content": "Hello"}], reference=[]))
            db.commit()
        yield dict(env, dialogs=dialogs, sessions=sessions, beta=beta, calls=calls, trace_calls=trace_calls)


def state(env: dict[str, Any]) -> Any:
    with Session(env["engine"]) as db:
        return [
            [dict(row._mapping) for row in db.execute(sa.select(model.__table__).where(condition).order_by(order))]
            for model, condition, order in [
                (Dialog, Dialog.id.in_(list(env["dialogs"].values())), Dialog.id),
                (API4Conversation, API4Conversation.dialog_id.in_(list(env["dialogs"].values())), API4Conversation.id),
            ]
        ]


def request(env: dict[str, Any], dialog: str, payload: dict[str, Any] | None = None, *, token: str = "owned", header: str | None = None) -> Any:
    headers = {"Authorization": header if header is not None else f"Bearer {env['beta'][token]}"}
    url = env["base"] + f"/api/v1/chatbots/{env['dialogs'][dialog]}"
    if payload is None:
        return env["client"].get(url + "/info", headers=headers, timeout=30)
    return env["client"].post(url + "/completions", headers=headers, json=payload, timeout=30)


def frames(text: str) -> list[dict[str, Any]]:
    return [json.loads(part.removeprefix("data:")) for part in text.split("\n\n") if part.startswith("data:")]


def assert_bot_rejected(response: Any) -> None:
    assert response.status_code == 200 and response.json() == {"code": RetCode.DATA_ERROR, "message": "Authorization is not valid!"}
    assert response.headers["cache-control"] == "no-store"


def test_denied_chatbot_dialogs_and_tokens_never_create_sse_or_write(bots: dict[str, Any]) -> None:
    env = bots
    before = state(env)
    for dialog, token in [("foreign", "owned"), ("owned", "foreign"), ("missing", "owned"), ("deleted", "owned"), ("owned", "inactive"), ("owned", "orphan"), ("owned", "ambiguous")]:
        for payload in [None, {"stream": True}, {"stream": False}]:
            response = request(env, dialog, payload, token=token)
            if token in {"inactive", "orphan", "ambiguous"}:
                assert_bot_rejected(response)
            else:
                assert response.status_code == 200 and response.json()["code"] == RetCode.AUTHENTICATION_ERROR, response.text
                assert response.json()["message"] == "authentication error: no access to this chatbot"
            assert response.headers["Content-Type"].startswith("application/json")
            assert state(env) == before
    for header in ["", "Bearer", "Bearer invalid", f"Basic {env['beta']['owned']}", f"Bearer {env['beta']['owned']} extra"]:
        for payload in [None, {"stream": True}]:
            response = request(env, "owned", payload, header=header)
            assert_bot_rejected(response)
            assert state(env) == before
    assert env["calls"] == []


def test_denied_sessions_cannot_use_request_user_id_as_actor(bots: dict[str, Any]) -> None:
    env = bots
    before = state(env)
    for session in ["other", "foreign", "wrong_owner", "unbound", "missing"]:
        for stream in [True, False]:
            response = request(env, "owned", {"session_id": env["sessions"][session], "stream": stream, "question": "blocked", "user_id": env["owners"][1], "tenant_id": env["owners"][1]})
            assert response.status_code == 200 and response.json()["code"] == RetCode.AUTHENTICATION_ERROR
            assert response.headers["Content-Type"].startswith("application/json")
            assert state(env) == before
    assert env["calls"] == []


def test_owned_chatbot_info_creation_and_resume_readback(bots: dict[str, Any]) -> None:
    env = bots
    info = request(env, "owned").json()
    assert info["code"] == 0 and info["data"] == {"title": "owned", "avatar": "avatar", "prologue": "Hello", "has_tavily_key": True}
    for stream in [True, False, None]:
        response = request(env, "owned", {"stream": stream, "user_id": env["owners"][1], "tenant_id": env["owners"][1]})
        assert response.status_code == 200
        prologue = frames(response.text if stream else response.json()["data"])[0]
        session_id = prologue["data"]["session_id"]
        assert UUID(session_id).hex == session_id and len(session_id) == 32
        with Session(env["engine"]) as db:
            session = db.get(API4Conversation, session_id)
            assert session is not None and session.user_id == env["owners"][0] and session.dialog_id == env["dialogs"]["owned"]
        resumed = request(env, "owned", {"stream": stream, "session_id": session_id, "question": "continue"})
        assert resumed.status_code == 200
        answer = frames(resumed.text)[0]["data"] if stream else resumed.json()["data"]
        assert answer["answer"] == "controlled answer" and answer["session_id"] == session_id
        with Session(env["engine"]) as db:
            saved = db.get(API4Conversation, session_id)
            assert saved is not None and any(message["content"] == "continue" for message in saved.message)
            assert saved.user_id == env["owners"][0]
    assert env["calls"] == [env["dialogs"]["owned"]] * 3
    assert len(env["trace_calls"]) == 3
    for call in env["trace_calls"]:
        assert call["session_id"] and call["trace_user_id"] == env["owners"][0]


def test_beta_scope_and_session_source_checked_before_chatbot_execution(bots: dict[str, Any]) -> None:
    env = bots
    dialog_id = env["dialogs"]["owned"]
    with Session(env["engine"]) as db:
        db.execute(sa.update(APIToken).where(APIToken.beta == env["beta"]["owned"]).values(dialog_id=dialog_id, source="dialog"))
        db.execute(sa.update(API4Conversation).where(API4Conversation.id == env["sessions"]["owned"]).values(source="agent"))
        db.commit()
    before = state(env)
    assert request(env, "owned").json()["code"] == 0
    headers = {"Authorization": f"Bearer {env['beta']['owned']}"}
    agent_url = env["base"] + f"/api/v1/agentbots/{dialog_id}"
    assert_bot_rejected(env["client"].get(agent_url + "/inputs", headers=headers, timeout=30))
    assert_bot_rejected(env["client"].post(agent_url + "/completions", headers=headers, json={"question": "blocked"}, timeout=30))
    for payload in [None, {"question": "blocked", "stream": True}]:
        assert_bot_rejected(request(env, "other", payload))
    response = request(env, "owned", {"session_id": env["sessions"]["owned"], "question": "blocked", "stream": False})
    assert response.status_code == 200 and response.json()["code"] == RetCode.AUTHENTICATION_ERROR
    with Session(env["engine"]) as db:
        db.execute(sa.update(APIToken).where(APIToken.beta == env["beta"]["owned"]).values(source="agent"))
        db.commit()
    assert_bot_rejected(request(env, "owned"))
    assert state(env) == before
    assert env["calls"] == []


def _blocked_stream(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, release: threading.Event, closed: threading.Event) -> Any:
    """Read the first SSE delta on a real socket, before releasing the generation."""

    async def answer(dialog: Dialog, messages: list[dict[str, Any]], db: Any, stream: bool, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        question = messages[-1]["content"]
        if question == "late":
            try:
                yield {"answer": "first", "reference": {"chunks": [{"chunk_id": "intermediate"}]}, "final": False}
                if not await asyncio.to_thread(release.wait, 10):
                    raise RuntimeError("provider was not released")
                yield {"answer": " delta", "final": False}
                yield {"answer": "first [ID:0] delta", "reference": {"chunks": [{"chunk_id": "late-source", "content_with_weight": "evidence"}]}, "prompt": "private rules", "final": True}
            finally:
                closed.set()
        else:
            assert question == "early"
            yield {"answer": "second", "reference": {}, "final": True}

    monkeypatch.setattr(conversation_service, "async_chat", answer)
    url = env["base"] + f"/api/v1/chatbots/{env['dialogs']['owned']}/completions"
    response = env["client"].post(
        url, headers={"Authorization": f"Bearer {env['beta']['owned']}"}, json={"session_id": env["sessions"]["owned"], "question": "late", "stream": True, "quote": True}, timeout=20, stream=True
    )
    lines = response.iter_lines(chunk_size=1)
    first = frames(next(lines).decode())[0]["data"]
    assert first["answer"] == "first" and first["reference"] == {} and not first["final"]
    return response, first, lines


def test_concurrent_iframe_requests_preserve_each_pair_and_reference(bots: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = bots
    sid = env["sessions"]["owned"]
    release, closed = threading.Event(), threading.Event()
    with Session(env["engine"]) as writer:
        current = writer.get(API4Conversation, sid)
        assert current is not None and current.message
        current.message = [*current.message, {"role": "user", "content": "old", "id": "initial"}, {"role": "assistant", "content": "answer", "id": "initial"}]
        current.reference = [{"chunks": [{"id": "initial-source"}]}]
        current.round = 1
        writer.commit()
    response, first, lines = _blocked_stream(env, monkeypatch, release, closed)
    with response:
        try:
            early = request(env, "owned", {"stream": False, "question": "early", "session_id": sid})
            assert early.status_code == 200 and early.json()["code"] == 0, early.text
            current_id = early.json()["data"]["id"]
            assert current_id and current_id != first["id"]
            with Session(env["engine"]) as reader:
                saved = reader.get(API4Conversation, sid)
                assert saved is not None and saved.round == 2 and saved.message and saved.message[-1]["content"] == "second"
        finally:
            release.set()
        wire = b"\n".join(lines).decode()
    assert closed.wait(2)
    assert not any(s in wire for s in ["private rules", "intermediate", "[ID:0]"])
    events = frames(wire.lstrip())
    assert len(events) == 3 and events[2]["data"] is True
    assert events[0]["data"]["answer"] == " delta" and events[0]["data"]["reference"] == {}
    final = events[1]["data"]
    assert final["final"] is True and final["answer"] == "" and final["reference"]["chunks"][0]["id"] == "late-source"
    assert all(item["data"]["id"] == first["id"] and item["data"]["session_id"] == sid for item in events[:2])
    with Session(env["engine"]) as reader:
        saved = reader.get(API4Conversation, sid)
        assert saved is not None and saved.round == 3 and saved.message and saved.reference
        assert [msg["content"] for msg in saved.message] == ["Hello", "old", "answer", "early", "second", "late", "first delta"]
        assert [msg["id"] for msg in saved.message[1:]] == ["initial", "initial", current_id, current_id, first["id"], first["id"]]
        assert all(msg["created_at"] > 0 for msg in saved.message[3:])
        assert len(saved.reference) == 3 and saved.reference[0]["chunks"] == [{"id": "initial-source"}]
        assert saved.reference[1] == {"chunks": [], "doc_aggs": []} and saved.reference[2] == final["reference"]


def test_cancelled_iframe_request_closes_provider_without_append(bots: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    release, closed = threading.Event(), threading.Event()
    before = state(bots)
    try:
        response, _, _lines = _blocked_stream(bots, monkeypatch, release, closed)
        response.close()
        assert closed.wait(4), "model iterator did not observe disconnect"
    finally:
        release.set()
    assert state(bots) == before


@pytest.mark.parametrize("change", ["dialog", "owner", "source", "disabled", "deleted", "rollback"])
def test_iframe_rechecks_session_inside_append_transaction(bots: dict[str, Any], monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    env = bots
    sid = env["sessions"]["owned"]
    release, closed = threading.Event(), threading.Event()
    response, _first, lines = _blocked_stream(env, monkeypatch, release, closed)
    with response:
        try:
            with Session(env["engine"]) as writer:
                if change == "disabled":
                    writer.execute(sa.update(Dialog).where(Dialog.id == env["dialogs"]["owned"]).values(status="0"))
                elif change == "deleted":
                    writer.execute(sa.delete(API4Conversation).where(API4Conversation.id == sid))
                else:
                    fields = {"dialog": {"dialog_id": env["dialogs"]["other"]}, "owner": {"user_id": env["owners"][1]}, "source": {"source": "agent"}, "rollback": {"round": 2147483647}}[change]
                    writer.execute(sa.update(API4Conversation).where(API4Conversation.id == sid).values(**fields))
                writer.commit()
            expected = state(env)
        finally:
            release.set()
        wire = b"\n".join(lines).decode()
    assert closed.wait(2)
    events = frames(wire.lstrip())
    assert events[-1]["code"] == 500 and not any(item.get("data") is True for item in events)
    assert all(value not in wire for value in ("late-source", "private rules", "UPDATE", "psycopg", "SQLAlchemy"))
    assert state(env) == expected


@pytest.mark.parametrize("stream", [True, False])
def test_iframe_keeps_zero_and_document_scope_and_sanitizes_provider_errors(bots: dict[str, Any], monkeypatch: pytest.MonkeyPatch, stream: bool) -> None:
    env = bots
    sid = env["sessions"]["owned"]
    for requested in [None, False, True, 0, 1, 2, 3, 4]:
        args: dict[str, Any] = {"session_id": sid, "question": "valid", "internet": 1, "doc_ids": "d1, d2,d1", "stream": stream}
        if requested is not None:
            args["reasoning"] = requested
        response = request(env, "owned", args)
        assert response.status_code == 200
        options = env["trace_calls"][-1]
        assert options.get("reasoning") == requested and type(options.get("reasoning")) is type(requested)
        assert options["doc_ids"] == "d1,d2" and options["quote"] is False and options["internet"] is True
    before = state(env)

    async def failure(*args: Any, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        if stream:
            yield {"answer": "partial", "final": False}
        raise RuntimeError("private provider credentials")

    monkeypatch.setattr(conversation_service, "async_chat", failure)
    response = request(env, "owned", {"session_id": sid, "question": "fail", "stream": stream})
    assert "private provider credentials" not in response.text
    events = frames(response.text) if stream else [response.json()]
    assert events[-1]["code"] == 500 and not any(event.get("data") is True for event in events)
    assert state(env) == before


@pytest.mark.parametrize(("allowed", "enabled", "requested"), [(True, "1", False), (False, "1", True), (True, "0", True), (True, "1", True)])
def test_iframe_sql_shortcut_respects_citation_settings(bots: dict[str, Any], monkeypatch: pytest.MonkeyPatch, allowed: bool, enabled: str, requested: bool) -> None:
    env = bots
    sid = env["sessions"]["owned"]
    with Session(env["engine"]) as db:
        db.execute(sa.update(Dialog).where(Dialog.id == env["dialogs"]["owned"]).values(prompt_config={"quote": allowed}, do_refer=enabled))
        db.commit()
    quoted = allowed and enabled == "1" and requested

    async def sql_answer(*args: Any, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        assert kwargs["quote"] is quoted
        yield {"answer": "|3| ##0$$|", "reference": {"chunks": [{"chunk_id": "aggregate-source", "content_with_weight": "row"}]}, "prompt": "private", "final": True}

    monkeypatch.setattr(conversation_service, "async_chat", sql_answer)
    response = request(env, "owned", {"session_id": sid, "question": "count", "stream": False, "quote": requested})
    assert response.status_code == 200 and response.json()["code"] == 0
    data = response.json()["data"]
    assert ("aggregate-source" in response.text) is quoted and ("##0$$" in data["answer"]) is quoted and "private" not in response.text
    with Session(env["engine"]) as reader:
        saved = reader.get(API4Conversation, sid)
        assert saved and saved.message and saved.message[-1]["content"] == data["answer"]
        assert saved.reference == [data["reference"]]
