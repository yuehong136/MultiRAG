"""Service callers cannot bypass the chatbot route authorization preflight."""

import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.db.db_models import API4Conversation, Dialog
from api.db.services import conversation_service as service


@pytest.mark.parametrize(
    ("dialog_tenant", "status", "session_dialog", "session_owner"),
    [("foreign", "1", "dialog", "tenant"), ("tenant", "0", "dialog", "tenant"), ("tenant", "1", "other", "tenant"), ("tenant", "1", "dialog", "foreign"), ("tenant", "1", "dialog", "")],
)
async def test_sync_and_async_services_reject_before_execution_or_writes(
    monkeypatch: pytest.MonkeyPatch, db: Session, async_db: AsyncSession, dialog_tenant: str, status: str, session_dialog: str, session_owner: str
) -> None:
    dialog = Dialog(id="dialog", tenant_id=dialog_tenant, status=status)
    session = API4Conversation(id="session", dialog_id=session_dialog, user_id=session_owner, message=[])
    monkeypatch.setattr(service.DialogService, "get_by_id", lambda *args: dialog)
    monkeypatch.setattr(service.API4ConversationService, "get_by_id", lambda *args: session)

    def unexpected(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("Denied chatbot reached execution or persistence")

    monkeypatch.setattr(service, "chat", unexpected)
    monkeypatch.setattr(service, "async_chat", unexpected)
    monkeypatch.setattr(service.API4ConversationService, "save", unexpected)
    monkeypatch.setattr(service.API4ConversationService, "append_message", unexpected)
    monkeypatch.setattr(service.API4ConversationService, "append_bot_turn", unexpected)
    with pytest.raises(PermissionError, match="no access"):
        next(service.iframe_completion(db, "dialog", "blocked", "session", tenant_id="tenant", user_id=session_owner))
    with pytest.raises(PermissionError, match="no access"):
        await anext(service.async_iframe_completion(async_db, "dialog", "blocked", "session", tenant_id="tenant", user_id=session_owner))
    assert session.message == []


async def test_services_recheck_after_preflight(monkeypatch: pytest.MonkeyPatch, db: Session, async_db: AsyncSession) -> None:
    dialog = Dialog(id="dialog", tenant_id="tenant", status="1")
    monkeypatch.setattr(service.DialogService, "get_by_id", lambda *args: dialog)
    assert service.validate_iframe_access(db, "dialog", "tenant") == (dialog, None)
    dialog.status = "0"
    with pytest.raises(PermissionError):
        next(service.iframe_completion(db, "dialog", "blocked", tenant_id="tenant"))
    with pytest.raises(PermissionError):
        await anext(service.async_iframe_completion(async_db, "dialog", "blocked", tenant_id="tenant"))


def test_public_history_removes_prior_citations_and_all_private_artifacts() -> None:
    session = API4Conversation(
        id="old",
        message=[
            {"role": "assistant", "content": "opening"},
            {"role": "system", "content": "old rules"},
            {"role": "assistant", "content": "opening 2"},
            {},
            None,
            {"role": "user", "content": "what is [ID:0]?"},
            {"role": "assistant", "content": "<think>private</think>visible[ID:0]##9$$<retrieving>internal steps</retrieving>", "prompt": "secret"},
            {"role": "user", "content": ""},
            {"role": "tool", "content": "internal"},
        ],
    )
    files = [{"name": "a.txt", "content": "visible"}]
    turn = service._IframeTurn(session, "new", files)
    assert turn.messages[:-1] == [{"role": "user", "content": "what is [ID:0]?"}, {"role": "assistant", "content": "visible"}]
    assert turn.messages[-1]["files"] == files
    turn.messages[-1]["files"][0].clear()
    assert turn.question["files"] == files
    assert session.message and "private" in session.message[6]["content"]


@pytest.mark.parametrize("mode", ["cancel", "missing-final", "private-only", "error", "incomplete-thought", "exception", "duplicate-final"])
async def test_no_incomplete_or_failed_public_turn_is_written(monkeypatch: pytest.MonkeyPatch, async_db: AsyncSession, mode: str) -> None:
    dialog = Dialog(id="d", tenant_id="owner", status="1")
    existing = API4Conversation(id="s", dialog_id="d", user_id="owner", message=[])
    monkeypatch.setattr(service, "validate_iframe_access", lambda *_: (dialog, existing))

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("incomplete turn reached SQL")

    monkeypatch.setattr(service.API4ConversationService, "append_bot_turn", forbidden)
    closed = False

    async def answers(*args: Any, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
        nonlocal closed
        try:
            if mode == "private-only":
                yield {"answer": "<think>secret</think>", "final": True}
                return
            yield {"answer": "partial", "final": False}
            if mode == "missing-final":
                return
            if mode == "exception":
                raise RuntimeError("secret")
            if mode == "incomplete-thought":
                yield {"answer": "", "start_to_think": True, "final": False}
            yield {"answer": "**ERROR**: secret" if mode == "error" else "partial", "final": True}
            if mode == "duplicate-final":
                yield {"answer": "second final", "final": True}
        finally:
            closed = True

    monkeypatch.setattr(service, "async_chat", answers)
    iterator = service.async_iframe_completion(async_db, "d", "q", "s", tenant_id="owner")
    if mode == "cancel":
        assert "partial" in await anext(iterator)
        await iterator.aclose()
    else:
        raw = [event async for event in iterator]
        assert "secret" not in "".join(raw)
        assert json.loads(raw[-1].removeprefix("data:"))["code"] == 500
        assert not any(json.loads(event.removeprefix("data:"))["data"] is True for event in raw)
    assert closed and existing.message == []
