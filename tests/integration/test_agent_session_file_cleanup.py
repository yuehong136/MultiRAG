"""Agent session and Agent deletion over the registered routes, with scratch SQL and independently read MinIO objects."""

from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
import requests
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import AgentExecutionOrigin, API4Conversation, Conversation, Dialog, UserCanvas, UserTenant
from api.db.services.agent_execution_service import snapshot_digest
from api.db.services.file_service import FileService
from api.db.services.runtime_attachment_service import GENERATED_FILES
from common.constants import RetCode
from tests.support.runtime_upload import read_object
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api

PNG = b"\x89PNG\r\n\x1a\n" + b"scratch image bytes"


@pytest.fixture
def agent_files_api(runtime_upload_api: dict[str, Any]) -> Iterator[dict[str, Any]]:
    from api.apps import manager

    env = runtime_upload_api
    env["agents"] = []
    env["chats"] = []
    # The fixture's second owner signs in with an API key; these routes take a login.
    env["logins"] = [manager.create_access_token(data={"sub": owner}) for owner in env["owners"]]
    try:
        yield env
    finally:
        with Session(env["engine"]) as db:
            db.execute(sa.delete(API4Conversation).where(API4Conversation.dialog_id.in_(env["agents"])))
            db.execute(sa.delete(UserCanvas).where(UserCanvas.id.in_(env["agents"])))
            db.execute(sa.delete(Conversation).where(Conversation.dialog_id.in_(env["chats"])))
            db.execute(sa.delete(Dialog).where(Dialog.id.in_(env["chats"])))
            db.commit()
        with env["engine"].connect() as db:
            assert db.scalar(sa.select(sa.func.count()).select_from(API4Conversation).where(API4Conversation.dialog_id.in_(env["agents"]))) == 0
            assert db.scalar(sa.select(sa.func.count()).select_from(UserCanvas).where(UserCanvas.id.in_(env["agents"]))) == 0
        env["record"]["agent_rows_removed"] = True


def agent(env: dict[str, Any], owner: int = 0) -> str:
    agent_id = uuid4().hex
    env["agents"].append(agent_id)
    with Session(env["engine"]) as db:
        db.add(UserCanvas(id=agent_id, user_id=env["owners"][owner], title=f"File cleanup scratch {agent_id[:8]}", dsl={"components": {}}))
        db.commit()
    return agent_id


def made(env: dict[str, Any], owner: int = 0, name: str = "image-1.png") -> dict[str, Any]:
    """A file a tool made for a run's user, and the note the run's Canvas keeps of it."""
    descriptor = FileService.store_runtime_file(env["owners"][owner], name, PNG, "image/png")
    assert read_object(env["storage"], env["bucket"], f"{descriptor['created_by']}-downloads/{descriptor['id']}") == PNG
    return {key: descriptor[key] for key in ("id", "name", "mime_type", "size", "created_by")}


def uploaded(env: dict[str, Any], owner: int = 0) -> dict[str, Any]:
    response = requests.post(
        env["base"] + "/api/v1/documents/upload",
        headers={"Authorization": f"Bearer {env['logins'][owner]}"},
        files={"file": ("owned.txt", b"session upload bytes", "text/plain")},
        timeout=30,
    )
    assert response.status_code == 200 and response.json()["code"] == 0, response.text
    return response.json()["data"]


def turn(attached: list[dict[str, Any]], images: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # As a run stores it: the attachments on the user's message, the note of what was made beside the answer,
    # whose text shows the images by link.
    answer = "\n".join(f"![{image['name']}](/api/v1/documents/runtime/{image['id']}/image)" for image in images)
    return [{"role": "user", "content": "draw", "files": attached}, {"role": "assistant", "content": answer, GENERATED_FILES: images}]


def session(env: dict[str, Any], agent_id: str, message: list[dict[str, Any]], *, runner: int = 0, origin: bool = False) -> str:
    session_id = uuid4().hex
    with Session(env["engine"]) as db:
        db.add(API4Conversation(id=session_id, dialog_id=agent_id, user_id=env["owners"][runner], message=message, dsl={}, source="agent"))
        db.flush()
        if origin:
            # What a signed-in run records of itself when it opens the session.
            db.add(
                AgentExecutionOrigin(
                    id=session_id,
                    tenant_id=db.get(UserCanvas, agent_id).user_id,
                    platform_user_id=env["owners"][runner],
                    agent_id=agent_id,
                    execution_mode="draft",
                    snapshot_digest=snapshot_digest({}),
                    snapshot_dsl={},
                )
            )
        db.commit()
    return session_id


def state(env: dict[str, Any]) -> tuple[set[str], set[str], set[str]]:
    """The Agents, their sessions and the stored objects, each read apart from the service under test."""
    with Session(env["engine"]) as db:
        agents = set(db.scalars(sa.select(UserCanvas.id).where(UserCanvas.id.in_(env["agents"]))))
        sessions = set(db.scalars(sa.select(API4Conversation.id).where(API4Conversation.dialog_id.in_(env["agents"]))))
    return agents, sessions, {item.object_name for item in env["storage"].list_objects(env["bucket"], recursive=True)}


def keys(*files: dict[str, Any]) -> set[str]:
    return {f"{file['created_by']}-downloads/{file['id']}{suffix}" for file in files for suffix in ("", ".upload.json")}


def delete_session(env: dict[str, Any], agent_id: str, session_id: str, *, login: int = 0) -> dict[str, Any]:
    response = requests.delete(env["base"] + f"/api/v1/agents/{agent_id}/sessions/{session_id}", headers={"Authorization": f"Bearer {env['logins'][login]}"}, timeout=30)
    assert response.status_code == 200, response.text
    return response.json()


def delete_agent(env: dict[str, Any], agent_id: str, *, login: int = 0) -> dict[str, Any]:
    response = requests.delete(env["base"] + f"/api/v1/agents/{agent_id}", headers={"Authorization": f"Bearer {env['logins'][login]}"}, timeout=30)
    assert response.status_code == 200, response.text
    return response.json()


def test_deleting_a_session_removes_the_attachment_and_the_image_it_alone_shows(agent_files_api: dict[str, Any]) -> None:
    env = agent_files_api
    agent_id = agent(env)
    attachment, image = uploaded(env), made(env)
    # A failed attempt keeps no answer: what it made is noted beside its input.
    failed_attempt = made(env, name="image-2.png")
    session_id = session(env, agent_id, [*turn([attachment], [image]), {"role": "user", "content": "again", "files": [], GENERATED_FILES: [failed_attempt]}])
    assert state(env)[2] == keys(attachment, image, failed_attempt)

    assert delete_session(env, agent_id, session_id) == {"retcode": 0, "retmsg": "success", "data": 1}

    assert state(env) == ({agent_id}, set(), set())
    again = delete_session(env, agent_id, session_id)
    assert again["retcode"] != 0 and "not found" in again["retmsg"]
    env["record"]["agent_session_readback"] = {"session_deleted": True, "objects_deleted": True}


@pytest.mark.parametrize("elsewhere", ["same_agent", "another_agent", "chat"])
def test_a_file_another_session_still_shows_outlives_the_deletion(agent_files_api: dict[str, Any], elsewhere: str) -> None:
    env = agent_files_api
    agent_id = agent(env)
    image = made(env)
    session_id = session(env, agent_id, turn([], [image]))
    if elsewhere == "chat":
        chat_id, other_id = uuid4().hex, uuid4().hex
        env["chats"].append(chat_id)
        with Session(env["engine"]) as db:
            db.add(Dialog(id=chat_id, tenant_id=env["owners"][0], name="File cleanup scratch", llm_id="controlled"))
            db.add(Conversation(id=other_id, dialog_id=chat_id, user_id=env["owners"][0], message=[{"role": "user", "content": "this one", "files": [image]}]))
            db.commit()
    else:
        other_agent = agent_id if elsewhere == "same_agent" else agent(env)
        other_id = session(env, other_agent, [{"role": "user", "content": "change it", "files": [image]}])

    assert delete_session(env, agent_id, session_id)["retcode"] == 0
    assert state(env)[2] == keys(image)

    if elsewhere == "chat":
        response = requests.delete(env["base"] + f"/api/v1/chats/{chat_id}/sessions", headers={"Authorization": f"Bearer {env['logins'][0]}"}, json={"ids": [other_id]}, timeout=30)
        assert response.json()["code"] == 0, response.text
    else:
        assert delete_session(env, other_agent, other_id)["retcode"] == 0
    assert state(env)[2] == set()


@pytest.mark.parametrize("origin", [True, False])
def test_whose_files_a_session_may_remove_is_what_the_server_recorded_of_its_run(agent_files_api: dict[str, Any], origin: bool) -> None:
    env = agent_files_api
    agent_id = agent(env)
    # The second user ran this session: the files are in that user's namespace, and the Agent's owner deletes it.
    theirs = made(env, owner=1)
    session_id = session(env, agent_id, turn([], [theirs]), runner=1, origin=origin)

    assert delete_session(env, agent_id, session_id)["retcode"] == 0

    agents, sessions, objects = state(env)
    assert (agents, sessions) == ({agent_id}, set())
    # A message's "created_by" alone names nobody's namespace: only the run's own record does.
    assert objects == (set() if origin else keys(theirs))


def test_deleting_an_agent_removes_its_sessions_and_their_files_and_nothing_else(agent_files_api: dict[str, Any]) -> None:
    env = agent_files_api
    agent_id, kept_agent = agent(env), agent(env)
    shared, first, second, attachment, kept = made(env), made(env), made(env), uploaded(env), made(env)
    ids = {session(env, agent_id, turn([], [shared, first])), session(env, agent_id, turn([attachment], [second, shared]))}
    kept_session = session(env, kept_agent, turn([], [kept]))
    assert state(env) == ({agent_id, kept_agent}, {*ids, kept_session}, keys(shared, first, second, attachment, kept))

    assert delete_agent(env, agent_id) == {"retcode": 0, "retmsg": "success", "data": True}

    assert state(env) == ({kept_agent}, {kept_session}, keys(kept))
    env["record"]["agent_readback"] = {"agent_deleted": True, "sessions_deleted": len(ids), "objects_deleted": True, "other_agent_untouched": True}


def test_an_agent_whose_session_files_cannot_be_removed_stays_to_be_deleted_again(agent_files_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = agent_files_api
    agent_id = agent(env)
    by_session = {session(env, agent_id, turn([], [image])): image for image in (made(env), made(env))}
    # Sessions go in the order of their IDs: the later one is where the cleanup stops.
    ids = sorted(by_session)
    stuck = by_session[ids[1]]
    original_rm = env["storage_adapter"].rm

    def failing_rm(namespace: str, key: str) -> Any:
        if key == stuck["id"]:
            raise OSError("controlled storage failure")
        return original_rm(namespace, key)

    with monkeypatch.context() as patch:
        patch.setattr(env["storage_adapter"], "rm", failing_rm)
        refused = delete_agent(env, agent_id)

    assert refused["retcode"] == RetCode.EXCEPTION_ERROR and "retry" in refused["retmsg"] and refused["data"] is False
    # The session before it is gone with its file; the one that could not be cleaned, and the Agent, remain.
    assert state(env) == ({agent_id}, {ids[1]}, keys(stuck))

    assert delete_agent(env, agent_id)["data"] is True
    assert state(env) == (set(), set(), set())
    env["record"]["agent_retry_readback"] = {"agent_kept_on_failure": True, "retry_removed_sql_and_objects": True}


def test_only_who_may_delete_reaches_a_session_or_a_file(agent_files_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = agent_files_api
    agent_id = agent(env)
    image = made(env)
    session_id = session(env, agent_id, turn([], [image]))
    before = state(env)

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("A refused deletion reached storage")

    monkeypatch.setattr(env["storage_adapter"], "rm", forbidden)
    for headers in ({}, {"Authorization": "Bearer invalid"}):
        for path in (f"/api/v1/agents/{agent_id}", f"/api/v1/agents/{agent_id}/sessions/{session_id}"):
            assert requests.delete(env["base"] + path, headers=headers, timeout=30).status_code == 401
    # Another user: not the Agent's owner, and with no access to it.
    assert delete_agent(env, agent_id, login=1)["retcode"] == RetCode.OPERATING_ERROR
    assert delete_session(env, agent_id, session_id, login=1)["retcode"] == RetCode.OPERATING_ERROR
    # A session is deleted through its own Agent only.
    assert delete_session(env, agent(env), session_id)["retcode"] != 0
    assert state(env)[1:] == before[1:]


def test_member_cannot_delete_another_runners_files(agent_files_api: dict[str, Any]) -> None:
    env = agent_files_api
    agent_id = agent(env)
    owner, member = env["owners"]
    with Session(env["engine"]) as db:
        db.execute(sa.update(UserCanvas).where(UserCanvas.id == agent_id).values(permission="team"))
        db.add(UserTenant(id=uuid4().hex, user_id=member, tenant_id=owner, role="normal", invited_by=owner, status="1"))
        db.commit()
    image = made(env)
    session_id = session(env, agent_id, turn([], [image]), origin=True)
    before = state(env)
    assert delete_session(env, agent_id, session_id, login=1)["retcode"] == RetCode.DATA_ERROR
    assert state(env) == before
    assert read_object(env["storage"], env["bucket"], f"{image['created_by']}-downloads/{image['id']}") == PNG
    owned = session(env, agent_id, [], runner=1, origin=True)
    assert delete_session(env, agent_id, owned, login=1)["retcode"] == 0
    assert state(env) == before
