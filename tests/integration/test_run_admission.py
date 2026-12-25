"""Cross-process HTTP and independent PostgreSQL proofs for H0-05.1."""

from __future__ import annotations

import json
import os
import signal
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.db.db_models import AgentExecutionOrigin, API4Conversation, Base, Tenant, User, UserCanvas, UserCanvasVersion, UserTenant
from api.db.run_models import CanvasScope, Run, RunCommand, RunEvent, RunInteraction, RunIssuer, RunOutbox, RunPermit, RunRequest
from api.run_platform import ledger, maintenance
from api.run_platform.commands import Refused
from api.run_platform.domain import RunStatus
from api.utils.web_session import SessionLoginManager, new_session_marker, session_id
from tests.support.database import scratch_database
from tests.support.run_admission import FIXTURE, GENER, OBSERVED, Lab, Replica, check, graph, race
from tests.support.run_admission import answer_binding as _answer
from tests.support.run_admission import cancel_binding as _cancel
from tests.support.run_admission import lab as lab
from tests.support.run_admission import other_finish as _other_finish
from tests.support.run_admission import pair_lab as pair_lab
from tests.support.run_admission_faults import barrier, blocked, cross, shorten, state

pytestmark = pytest.mark.integration


def test_real_web_session_admission_and_form(lab: Lab) -> None:
    run = lab.create()
    identifier = run["id"]
    assert run["status"] == "queued" and run["version"] == run["last_event_seq"] == 2
    wait = lab.wait(run)
    assert check(lab.a.read(identifier), 200)["run"] == wait
    binding, answer = _answer(wait)
    reservation = lab.b.reserve(binding)
    accepted = check(lab.a.send(reservation, body=answer, run_id=identifier), 202)["run"]
    assert accepted["status"] == "queued" and accepted["version"] == 5
    proof = lab.proof(identifier)
    assert proof["waits"][0][1] == "submitted"
    row = lab.a.reserve(_cancel(identifier))
    check(lab.b.send(row, run_id=identifier), 200)
    assert lab.proof(identifier)["status"] == "cancelled"


def _session(lab: Lab, *, release: bool = True) -> str:
    response = lab.a.client.post(
        f"/api/v1/agents/{lab.agent}/sessions", headers={"Authorization": "Bearer " + lab.a.tokens["owner"]}, json={"release": release, "user_id": lab.people["foreign"][0], "name": "display"}
    )
    data = response.json()
    assert response.status_code == 200 and data["retcode"] == 0, (response.status_code, data.get("retcode"))
    session_id = str(data["data"]["id"])
    lab.record("legacy", release=release, status=response.status_code, session_id=session_id)
    return session_id


def test_import_uses_the_actual_server_snapshot_and_hides_old_state(lab: Lab) -> None:
    thread = _session(lab)
    binding = lab.message("session", thread)
    with Session(lab.engine) as db:
        origin = db.get_one(AgentExecutionOrigin, thread)
        history = db.get_one(API4Conversation, thread)
        release = db.get_one(UserCanvasVersion, lab.version)
        assert origin and history and release
        assert origin.agent_revision_id == lab.version and origin.platform_user_id == lab.owner
        assert origin.snapshot_dsl == history.dsl and release.dsl != origin.snapshot_dsl
        before = history.message
    check(lab.b.register(binding, role="foreign"), 404)
    check(lab.b.register(binding, role="admin"), 404)
    run = lab.create("session", thread)
    assert run["thread_id"] != thread
    alias = lab.message("session", run["thread_id"])
    duplicate = lab.b.reserve(alias)
    check(lab.a.send(duplicate, body=lab.create_body(alias)), 409, "RUN_STATE_CONFLICT")
    with Session(lab.engine) as db, db.begin():
        assert db.get_one(API4Conversation, thread).message == before
        db.get_one(API4Conversation, thread).errors = "synthetic-private-run-payload"
    # A later v1 edit blocks execution but cannot disclose the state to a
    # foreign actor, or prevent the legitimate owner from cancelling.
    check(lab.b.register(binding), 409, "TARGET_REVISION_CONFLICT")
    check(lab.b.register(binding, role="admin"), 404)
    with pytest.raises(Refused, match="TARGET_REVISION_CONFLICT"):
        lab.wait(run)
    check(lab.b.read(run["id"]), 200)
    check(lab.a.send(lab.b.reserve(_cancel(run["id"])), run_id=run["id"]), 200)
    with Session(lab.engine) as db, db.begin():
        db.get_one(API4Conversation, thread).errors = None
        db.get_one(AgentExecutionOrigin, thread).snapshot_digest = "a" * 64
    check(lab.b.register(binding), 404)
    check(lab.b.register(binding, role="foreign"), 404)
    check(lab.b.register(lab.message("session", _session(lab, release=False))), 409)


def test_draft_scope_alias_and_explicit_safe_retry(lab: Lab) -> None:
    create = lab.message("draft")
    left, right = lab.a.reserve(create), lab.b.reserve(create)
    body = lab.create_body(create)
    a, b = race(lambda: lab.a.send(left, body=body), lambda: lab.b.send(right, body=body))
    assert sorted([a.status_code, b.status_code]) == [202, 409]
    run = check(a if a.status_code == 202 else b, 202)["run"]
    occupied = right if a.status_code == 202 else left
    attempt = lab.message("session", run["thread_id"])
    alias = lab.a.reserve(attempt)
    check(lab.b.send(alias, body=lab.create_body(attempt)), 409, "RUN_STATE_CONFLICT")
    check(lab.b.register(create, role="admin"), 404)
    check(lab.b.register(create, role="foreign"), 404)
    stale = create | {"history_revision": 1}
    check(lab.b.send(lab.a.reserve(stale), body=lab.create_body(stale)), 409, "TARGET_REVISION_CONFLICT")
    assert check(lab.b.lookup(occupied), 200)["status"] == "reserved"
    retry = lab.a.reserve({"operation": "retry", "run_id": run["id"]})
    check(lab.b.send(retry, body=FIXTURE["retry"], run_id=run["id"]), 409, "RUN_STATE_CONFLICT")
    check(lab.a.send(lab.b.reserve(_cancel(run["id"])), run_id=run["id"]), 200)
    first, second = race(lambda: lab.a.send(retry, body=FIXTURE["retry"], run_id=run["id"]), lambda: lab.b.send(retry, body=FIXTURE["retry"], run_id=run["id"]))
    linked = check(first, 202)["run"]
    assert linked == check(second, 202)["run"] and linked["id"] != run["id"] and linked["previous_id"] == run["id"] and linked["thread_id"] == run["thread_id"]
    check(lab.b.send(occupied, body=body), 409, "RUN_STATE_CONFLICT")
    assert lab.proof(linked["id"])["events"] == ["run.accepted", "run.queued"]
    with Session(lab.engine) as reader:
        rows = list(reader.scalars(sa.select(CanvasScope).where(CanvasScope.agent_id == lab.agent)))
        assert len(rows) == 1 and rows[0].history_revision == 0


def test_a_run_that_was_allowed_to_act_is_never_retried(lab: Lab) -> None:
    """No graph of the pilot gets here. The permit alone decides, whatever else would allow it."""
    create = lab.message()
    run = check(lab.a.send(lab.a.reserve(create), body=lab.create_body(create)), 202)["run"]
    check(lab.a.send(lab.a.reserve(_cancel(run["id"])), run_id=run["id"]), 200)
    retry = lab.a.reserve({"operation": "retry", "run_id": run["id"]})
    command = uuid4().hex
    with Session(lab.engine) as db, db.begin():
        now, row = db.scalars(sa.select(sa.func.clock_timestamp())).one(), db.get_one(Run, run["id"])
        digests = {"args_digest": "0" * 64, "policy_revision": "0" * 64}
        db.add(RunCommand(id=command, tenant_id=row.tenant_id, run_id=row.id, account_ref="bank-1", operation="pay", business_key=command, state="applied", created_at=now, settled_at=now, **digests))
        db.flush()
        db.add(RunPermit(id=uuid4().hex, command_id=command, fence=1, issued_at=now, send_before=now + timedelta(seconds=10), **digests))
    check(lab.b.send(retry, body=FIXTURE["retry"], run_id=run["id"]), 409, "RUN_STATE_CONFLICT")
    with Session(lab.engine) as db, db.begin():
        db.execute(sa.delete(RunPermit).where(RunPermit.command_id == command))
        db.execute(sa.delete(RunCommand).where(RunCommand.id == command))
    # The refusal has not used up the key.
    check(lab.b.send(retry, body=FIXTURE["retry"], run_id=run["id"]), 202)


def test_admission_binds_source_digest_and_release(lab: Lab) -> None:
    draft = lab.message("draft")
    key = lab.a.reserve(draft)
    release = lab.message()
    other = lab.a.reserve(release)
    with Session(lab.engine) as db, db.begin():
        current = db.get_one(UserCanvas, lab.agent)
        assert isinstance(current.dsl, dict)
        current.dsl = current.dsl | {"changed": True}
        db.get_one(UserCanvasVersion, lab.version).release = False
    check(lab.b.send(key, body=lab.create_body(draft)), 409, "TARGET_REVISION_CONFLICT")
    check(lab.b.send(other, body=lab.create_body(release)), 404)
    check(lab.b.lookup(other), 404)
    with Session(lab.engine) as db:
        assert db.scalar(sa.select(CanvasScope.id).where(CanvasScope.agent_id == lab.agent)) is None
        assert db.get_one(RunRequest, other["request_ref"]).accepted_at is None
        assert db.get_one(RunRequest, key["request_ref"]).accepted_at is None


@pytest.mark.parametrize("mode", ["published", "draft"])
def test_unfinishable_graph_is_named_and_leaves_the_key_unused(lab: Lab, mode: str) -> None:
    saved = json.loads((Path(__file__).parents[1] / "fixtures/run_platform/v2/web_switch.json").read_text(encoding="utf-8"))
    refused = []
    for name in ("alone", "both"):
        lab.canvas()
        with Session(lab.engine) as db, db.begin():
            db.get_one(UserCanvas, lab.agent).dsl = saved[name]
            db.get_one(UserCanvasVersion, lab.version).dsl = saved[name]
        binding = lab.message(mode)
        key = lab.a.reserve(binding)
        response = lab.b.send(key, body=lab.create_body(binding))
        if name == "both":
            assert check(response, 202)["run"]["status"] == "queued"
            break
        error = check(response, 422, "RUN_OPERATION_UNSUPPORTED")["error"]
        refused.append(error["details"])
        assert check(lab.a.lookup(key), 200)["status"] == "reserved"
        with Session(lab.engine) as db:
            assert db.get_one(RunRequest, key["request_ref"]).accepted_at is None
            assert db.scalar(sa.select(CanvasScope.id).where(CanvasScope.agent_id == lab.agent)) is None
    assert refused == [{"reason": "branch_dependency_not_selected", "switch_id": "Switch:route", "component_id": "Message:b", "requires": "Message:a"}]


def test_same_ticket_same_key_cross_version_and_unambiguous_intent(lab: Lab) -> None:
    binding = lab.message()
    ticket = lab.a.ticket()
    check(lab.b.lookup({"ticket": ticket}, original=True), 404)
    a, b = race(lambda: lab.a.register(binding, ticket=ticket), lambda: lab.b.register(binding, ticket=ticket))
    assert sorted([a.status_code, b.status_code]) == [200, 201]
    first = a.json()
    for field in ("request_key", "request_ref", "first_use_until", "replay_until"):
        assert first[field] == b.json()[field]
    check(lab.b.register(lab.message("draft"), ticket=ticket), 409, "IDEMPOTENCY_KEY_REUSED")
    body = lab.create_body(binding)
    x, y = race(lambda: lab.b.send(first, body=body), lambda: lab.a.send(first, body=body))
    run = check(x, 202)["run"]
    assert run == check(y, 202)["run"]
    changed = lab.create_body(binding, "new")
    check(lab.b.send(first, body=changed), 409, "IDEMPOTENCY_KEY_REUSED")
    check(lab.a.register(_cancel(run["id"]), ticket=ticket), 409, "IDEMPOTENCY_KEY_REUSED")
    summary = check(lab.b.register(binding, ticket=ticket), 200)
    assert summary["status"] == "accepted" and summary["run_id"] == run["id"] and "request_key" not in summary
    assert check(lab.b.lookup(first, abandon=True), 200)["status"] == "accepted"
    assert lab.proof(run["id"])["events"] == ["run.accepted", "run.queued"]
    # An explicit new published conversation with the same text is a new intent.
    assert lab.create()["id"] != run["id"]


@pytest.mark.parametrize("same_key", [True, False])
@pytest.mark.parametrize("same_answer", [True, False])
def test_grouped_answer_one_consumption_and_reentry(lab: Lab, same_key: bool, same_answer: bool) -> None:
    run = lab.create()
    wait = lab.wait(run)
    binding, answer = _answer(wait)
    key = lab.a.reserve(binding)
    peer = key if same_key else lab.b.reserve(binding)
    response = answer["response"]
    other_answer = answer if same_answer else answer | {"response": response | {"UserFillUp:first": {"name": "different", "approved": True}}}
    for changes in ({}, {"UserFillUp:first": response["UserFillUp:first"]}, response | {"unrelated": {}}, response | {"UserFillUp:second": {"name": "n", "count": False}}):
        check(lab.b.send(key, body=answer | {"response": changes}, run_id=run["id"]), 400)
    assert check(lab.b.lookup(key), 200)["status"] == "reserved"
    left, right = race(lambda: lab.a.send(key, body=answer, run_id=run["id"]), lambda: lab.b.send(peer, body=other_answer, run_id=run["id"]))
    success = left.status_code == 202
    winner = key if success else peer
    accepted = check(left if success else right, 202)["run"]
    if same_key and same_answer:
        assert check(right, 202)["run"] == accepted
    else:
        check(right if success else left, 409, "IDEMPOTENCY_KEY_REUSED" if same_key else "INTERACTION_STATE_CONFLICT")
    proof = lab.proof(run["id"])
    assert proof["events"].count("interaction.submitted") == 1 and len(proof["receipts"]) == 2
    submission = proof["waits"][0][2]
    with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
        lab.wait(accepted, "wrong")
    second = lab.wait(accepted, submission)
    with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
        lab.wait(accepted, submission)
    assert second["interaction"]["interaction_id"] != binding["interaction_id"]
    assert check(lab.b.send(winner, body=answer if success else other_answer, run_id=run["id"]), 202)["run"] == second
    check(lab.a.send(lab.b.reserve(binding), body=answer, run_id=run["id"]), 409, "INTERACTION_STATE_CONFLICT")
    fresh, body = _answer(second)
    queued = check(lab.a.send(lab.b.reserve(fresh), body=body, run_id=run["id"]), 202)["run"]
    assert queued["version"] == 8
    with Session(lab.engine) as db:
        first = db.get_one(RunInteraction, binding["interaction_id"])
        later = db.get_one(RunInteraction, fresh["interaction_id"])
        assert first.response is not None
        assert first.applied_at and first.response == (answer if success else other_answer)["response"] == later.checkpoint["answers"]
        assert later.submission_id != first.submission_id and later.response == answer["response"] and later.applied_at is None
        assert first.response["UserFillUp:second"]["count"] == 0 and type(first.response["UserFillUp:second"]["count"]) is int
        assert isinstance(first.response["UserFillUp:first"]["approved"], bool)
    check(lab.a.send(lab.b.reserve(_cancel(run["id"])), run_id=run["id"]), 200)
    retry = lab.b.reserve({"operation": "retry", "run_id": run["id"]})
    check(lab.a.send(retry, body=FIXTURE["retry"], run_id=run["id"]), 409)
    assert lab.proof(run["id"])["events"].count("interaction.submitted") == 2


def _version_eight(lab: Lab) -> str:
    run = lab.create()
    prior = None
    for _ in range(2):
        wait = lab.wait(run, prior)
        binding, body = _answer(wait)
        run = check(lab.b.send(lab.a.reserve(binding), body=body, run_id=run["id"]), 202)["run"]
        prior = lab.proof(run["id"])["waits"][-1][2]
    assert run["version"] == 8
    return str(run["id"])


@pytest.mark.parametrize("observed", [7, 8, 12, None])
def test_new_cancel_checks_both_sides_then_same_key_refreshes(lab: Lab, observed: int | None) -> None:
    identifier = _version_eight(lab)
    binding = _cancel(identifier)
    key = lab.a.reserve(binding)
    before = lab.proof(identifier)
    reason = {"reason_code": "user_requested"}
    body = reason if observed is None else reason | {"observed_run_version": observed}
    for invalid in ("8", False, True, None, 0, -1, 8.0):
        check(lab.a.send(key, run_id=identifier, body=reason | {"observed_run_version": invalid}), 400)
    if observed in {7, 12}:
        check(lab.b.send(key, run_id=identifier, body=body), 409, "RUN_STATE_CONFLICT")
        assert lab.proof(identifier) == before
        assert check(lab.b.lookup(key, original=True), 200)["status"] == "reserved"
        assert check(lab.a.lookup(key), 200)["status"] == "reserved"
        body = FIXTURE["cancel"]
    result = check(lab.a.send(key, run_id=identifier, body=body), 200)
    assert result["run"] == {"id": identifier, "status": "cancelled", "version": 10}
    first = lab.proof(identifier)
    assert first["cutoff"] - first["intent"] == timedelta(seconds=30)
    assert first["events"][-2:] == ["run.cancel_requested", "run.cancelled"]
    assert check(lab.b.send(key, run_id=identifier, body=body), 200) == result
    for alternate in (body | {"reason_code": "superseded"}, body | {"observed_run_version": 12}, reason if observed is not None else FIXTURE["cancel"]):
        check(lab.b.send(key, run_id=identifier, body=alternate), 409, "IDEMPOTENCY_KEY_REUSED")
    assert first == lab.proof(identifier)
    unspent = lab.b.reserve(binding)
    check(lab.a.send(unspent, run_id=identifier, body=reason | {"observed_run_version": 99}), 200)
    current = lab.proof(identifier)
    assert len(current["receipts"]) == len(first["receipts"]) + 1
    assert current | {"receipts": first["receipts"]} == first


def test_in_progress_and_terminal_override_stale_and_future_observations(lab: Lab) -> None:
    identifier = lab.create()["id"]
    key = lab.a.reserve(_cancel(identifier))
    assert lab.host(lambda db: _other_finish(db, identifier, pending=True))
    before = lab.proof(identifier)
    body = {"reason_code": "superseded", "observed_run_version": 1}
    assert check(lab.b.send(key, run_id=identifier, body=body), 202)["run"]["status"] == "cancel_requested"
    check(lab.b.send(key, run_id=identifier, body=FIXTURE["cancel"]), 409, "IDEMPOTENCY_KEY_REUSED")
    check(lab.b.send(lab.a.reserve(_cancel(identifier)), run_id=identifier, body=FIXTURE["cancel"]), 202)
    assert lab.proof(identifier) | {"receipts": before["receipts"]} == before

    async def finish(db: AsyncSession) -> None:
        run = await db.get(Run, identifier, with_for_update=True)
        assert run
        await ledger.append(db, run, await ledger.clock(db), "run.interrupted", target=RunStatus.INTERRUPTED)

    lab.host(finish)
    assert check(lab.a.send(key, run_id=identifier, body=body), 200)["run"]["status"] == "interrupted"
    assert lab.proof(identifier)["cutoff"] == before["cutoff"]
    retry = lab.b.reserve({"operation": "retry", "run_id": identifier})
    check(lab.a.send(retry, body=FIXTURE["retry"], run_id=identifier), 409, "RUN_STATE_CONFLICT")


@pytest.mark.parametrize(("caller", "other"), [("owner", "admin"), ("owner", "service"), ("admin", "service"), ("admin", "owner"), ("service", "owner"), ("service", "admin")])
def test_cross_actor_keys_are_private_even_with_cancel_grants(lab: Lab, caller: str, other: str) -> None:
    identifier = lab.wait(lab.create())["id"]
    binding = _cancel(identifier)
    key = lab.a.reserve(binding, caller)
    for role in (other, "foreign"):
        check(lab.b.lookup(key, role=role), 404)
        check(lab.b.lookup(key, role=role, original=True), 404)
        check(lab.b.lookup(key, role=role, abandon=True), 404)
        check(lab.b.register(binding, role=role, ticket=key["ticket"]), 404)
        check(lab.b.send(key, role=role, run_id=identifier), 404)
    check(lab.b.send(key, role=other, run_id=identifier, body={"reason_code": "user_requested", "observed_run_version": False}), 404)
    assert check(lab.a.lookup(key, role=caller), 200)["status"] == "reserved"
    left, right = race(lambda: lab.a.send(key, role=caller, run_id=identifier), lambda: lab.b.send(key, role=other, run_id=identifier))
    own = check(left, 200)["run"]
    assert set(own) == {"id", "status", "version"}
    check(right, 404)
    check(lab.a.send(key, role=other, run_id=identifier), 404)
    peer = lab.b.reserve(binding, other)
    check(lab.a.send(peer, role=other, run_id=identifier), 200)
    for role in ("admin", "service", "foreign"):
        check(lab.a.read(identifier, role=role), 404)
    proof = lab.proof(identifier)
    assert len({actor for _, op, _, actor in proof["receipts"] if op == "cancel"}) == 2
    assert proof["waits"][0][1] == "cancelled" and proof["events"].count("run.cancel_requested") == 1
    assert proof["status"] == "cancelled"


@pytest.mark.parametrize("role", ["service", "admin"])
def test_revoked_grant_hides_receipt_and_does_not_consume_foreign_key(lab: Lab, role: str) -> None:
    identifier = lab.create()["id"]
    key = lab.b.reserve(_cancel(identifier), role)
    with lab.engine.begin() as db:
        db.execute(sa.text("UPDATE test_controls SET active=false WHERE agent=:id AND role=:role"), {"id": lab.agent, "role": role})
    check(lab.a.send(key, role=role, run_id=identifier), 404)
    check(lab.b.lookup(key, role=role), 404)
    check(lab.b.lookup(key, role=role, original=True), 404)
    check(lab.a.send(key, role="owner", run_id=identifier), 404)
    assert lab.proof(identifier)["status"] == "queued"
    check(lab.a.send(lab.b.reserve(_cancel(identifier)), run_id=identifier), 200)
    check(lab.b.send(key, role=role, run_id=identifier), 404)
    with Session(lab.engine) as db:
        assert db.get_one(RunRequest, key["request_ref"]).accepted_at is None


def _pending(lab: Lab, row: dict[str, Any]) -> None:
    one, two = race(lambda: lab.b.lookup(row, original=True), lambda: lab.b.lookup(row))
    for response in (one, two):
        error = check(response, 503, "RUN_CONTROL_PLANE_UNAVAILABLE")["error"]
        assert error["details"] == OBSERVED and error["message"] == "Request outcome pending."


def _lookups(lab: Lab, row: dict[str, Any], status: str) -> None:
    for original in (True, False):
        read = check(lab.b.lookup(row, original=original), 200)
        assert read["status"] == status and read["request_ref"] == row["request_ref"] and "request_key" not in read
        assert read["next_action"] == {"reserved": "recover_original", "closed_unused": "confirm_new_intent", "accepted": "observe", "closed_accepted": "observe"}[status]


@pytest.mark.parametrize("outcome", ["commit", "rollback", "abandon", "kill"])
def test_expired_but_undecided_gets_cannot_issue_or_conclude(lab: Lab, outcome: str) -> None:
    binding = lab.message()
    row = lab.a.reserve(binding)
    ref = row["request_ref"]
    body = lab.create_body(binding)
    with ThreadPoolExecutor(2) as pool, barrier(lab, "received", rollback=outcome == "rollback") as guard:
        deadline = shorten(lab, ref, 1.6)
        first = pool.submit(lab.a.send, row, body=body)
        pid = blocked(lab, lab.a, guard.scalar(sa.select(sa.func.pg_backend_pid())))
        _lookups(lab, row, "reserved")
        assert state(lab, ref)["db_time"] < deadline
        cross(guard, deadline)
        _pending(lab, row)
        assert lab.host(lambda db: maintenance.seal_expired(db, GENER)) == 0
        latest = state(lab, ref)
        assert latest["db_time"] >= deadline and latest["recoverable"] and latest["closed_at"] is latest["accepted_at"] is None
        if outcome == "abandon":
            last = pool.submit(lab.b.lookup, row, abandon=True)
            blocked(lab, lab.b, pid)
        if outcome == "kill":
            lab.a.process.kill()
            lab.a.process.join(10)
        guard.rollback()
        if outcome in {"rollback", "kill"}:
            if outcome == "rollback":
                check(first.result(), 503)
            else:
                with pytest.raises(httpx.TransportError):
                    first.result()
                lab.a.stop(kill=True)
            _pending(lab, row)
            assert lab.host(lambda db: maintenance.oldest_unsealed(db, GENER)) > timedelta()
        else:
            run = check(first.result(), 202)["run"]
            if outcome == "abandon":
                assert check(last.result(), 200)["status"] == "accepted"
            _lookups(lab, row, "accepted")
            current = state(lab, ref)
            assert current["accepted_at"] < current["first_until"] < current["db_time"] and not current["recoverable"]
            assert lab.proof(run["id"])["events"] == ["run.accepted", "run.queued"]
            assert check(lab.b.send(row, body=body), 202)["run"] == run
            return
    if outcome == "kill":
        lab.a.start()
    check(lab.a.send(row, body=body), 410, "REQUEST_KEY_CLOSED")
    _pending(lab, row)
    with ThreadPoolExecutor(1) as pool, barrier(lab, "seal") as guard:
        sealing = pool.submit(lab.a.lookup, row, abandon=True)
        blocked(lab, lab.a)
        _pending(lab, row)
        guard.rollback()
        assert check(sealing.result(), 200)["status"] == "closed_unused"
    _lookups(lab, row, "closed_unused")
    final = state(lab, ref)
    assert final["closed_at"] and not final["recoverable"] and not final["accepted_at"]
    check(lab.a.send(row, body=body), 410, "REQUEST_KEY_CLOSED")
    with Session(lab.engine) as reader:
        assert reader.scalar(sa.select(CanvasScope).where(CanvasScope.agent_id == lab.agent)) is None


def test_seal_first_and_queued_writer_waits_past_deadline(lab: Lab) -> None:
    binding = lab.message()
    row = lab.b.reserve(binding)
    body = lab.create_body(binding)
    with ThreadPoolExecutor(2) as pool, barrier(lab, "seal") as guard:
        seal = pool.submit(lab.a.lookup, row, abandon=True)
        first = blocked(lab, lab.a)
        second = pool.submit(lab.b.send, row, body=body)
        blocked(lab, lab.b, first)
        guard.rollback()
        assert check(seal.result(), 200)["status"] == "closed_unused"
        check(second.result(), 410, "REQUEST_KEY_CLOSED")
    before = state(lab, row["request_ref"])
    _lookups(lab, row, "closed_unused")
    check(lab.a.lookup(row, abandon=True), 200)
    assert state(lab, row["request_ref"])["closed_at"] == before["closed_at"]
    check(lab.a.register(binding, ticket=row["ticket"]), 410, "REQUEST_KEY_CLOSED")
    row = lab.a.reserve(binding)
    ref = row["request_ref"]
    deadline = shorten(lab, ref, 1.25)
    with ThreadPoolExecutor(1) as pool, lab.engine.connect() as locker:
        locker.execute(sa.select(RunRequest.id).where(RunRequest.id == ref).with_for_update())
        late = pool.submit(lab.a.send, row, body=body)
        blocked(lab, lab.a)
        cross(locker, deadline)
        locker.commit()
        check(late.result(), 410, "REQUEST_KEY_CLOSED")
    _pending(lab, row)
    assert lab.host(lambda db: maintenance.seal_expired(db, GENER, limit=1)) == 1
    assert lab.host(lambda db: maintenance.seal_expired(db, GENER)) == 0
    _lookups(lab, row, "closed_unused")


def test_deadline_is_rechecked_at_final_write_after_staging_events(lab: Lab) -> None:
    binding = lab.message("draft")
    row = lab.a.reserve(binding)
    with ThreadPoolExecutor(1) as pool, barrier(lab, "event") as guard:
        deadline = shorten(lab, row["request_ref"], 1.25)
        call = pool.submit(lab.a.send, row, body=lab.create_body(binding))
        blocked(lab, lab.a)
        cross(guard, deadline)
        guard.rollback()
        check(call.result(), 410, "REQUEST_KEY_CLOSED")
    _pending(lab, row)
    assert lab.host(lambda db: maintenance.seal_expired(db, GENER)) == 1
    _lookups(lab, row, "closed_unused")
    with Session(lab.engine) as reader:
        assert reader.scalar(sa.select(CanvasScope).where(CanvasScope.agent_id == lab.agent)) is None


@pytest.mark.parametrize("point", ["scope", "event", "ready", "received", "checkpoint"])
def test_storage_fault_preserves_last_boundary(lab: Lab, point: str) -> None:
    binding = lab.message()
    row = lab.a.reserve(binding)
    with barrier(lab, point, rollback=True) as guard:
        guard.rollback()
        if point == "checkpoint":
            run = check(lab.b.send(row, body=lab.create_body(binding)), 202)["run"]
            before = lab.proof(run["id"])
            with pytest.raises(sa.exc.DBAPIError):
                lab.wait(run)
            assert lab.proof(run["id"]) == before
        else:
            check(lab.b.send(row, body=lab.create_body(binding)), 503)
            _lookups(lab, row, "reserved")
            with Session(lab.engine) as reader:
                assert reader.scalar(sa.select(CanvasScope).where(CanvasScope.agent_id == lab.agent)) is None
    created = check(lab.a.send(row, body=lab.create_body(binding)), 202)["run"]
    assert len(lab.proof(created["id"])["receipts"]) == 1
    assert lab.wait(created)["version"] == 4


def _intent(lab: Lab, op: str) -> tuple[dict[str, Any], dict[str, Any]]:
    if op == "message":
        binding = lab.message()
        return binding, lab.create_body(binding)
    run = lab.create()
    if op == "interaction":
        return _answer(lab.wait(run))
    if op == "cancel":
        return _cancel(run["id"]), {"reason_code": "user_requested"}
    assert op == "retry"
    check(lab.a.send(lab.b.reserve(_cancel(run["id"])), run_id=run["id"]), 200)
    return {"operation": "retry", "run_id": run["id"]}, FIXTURE["retry"]


def _lose(lab: Lab, phase: str, do: Callable[[], httpx.Response]) -> None:
    # The actual HTTP client leaves without consuming even the status line.
    lab.a.observed.clear()
    lab.a.hold.clear()
    try:
        with pytest.raises(httpx.ReadTimeout):
            do()
        assert lab.a.observed.is_set()
        lab.record("lost-response", phase=phase, server=lab.a.name)
    finally:
        lab.a.hold.set()


@pytest.mark.parametrize("op", ["message", "interaction", "cancel", "retry"])
def test_client_without_run_id_recovers_from_every_lost_ack(lab: Lab, op: str) -> None:
    binding, body = _intent(lab, op)
    identifier = binding.get("run_id", "")
    with Session(lab.engine) as reader:
        before = reader.execute(sa.select(sa.func.count()).select_from(RunRequest)).scalar_one()
    _lose(lab, "metadata", lambda: lab.a.call("/reservation-tickets", timeout=0.55))
    with Session(lab.engine) as reader:
        assert reader.scalar(sa.select(sa.func.count()).select_from(RunRequest)) == before
    ticket = lab.a.ticket()
    # Remove the server response on both sides of the registration commit.
    with barrier(lab, "reservation", rollback=True) as guard:
        guard.rollback()
        _lose(lab, "register-before", lambda: lab.a.call("/request-keys", key=ticket, body=binding, timeout=0.55))
    check(lab.b.lookup({"ticket": ticket}, original=True), 404)
    _lose(lab, "register-after", lambda: lab.a.call("/request-keys", key=ticket, body=binding, timeout=0.55))
    only = check(lab.b.lookup({"ticket": ticket}, original=True), 200)
    assert only["status"] == "reserved" and "request_key" not in only
    key = check(lab.b.register(binding, ticket=ticket), 200) | {"ticket": ticket}
    again = check(lab.a.register(binding, ticket=ticket), 200)
    assert key["request_key"] == again["request_key"] and key["first_use_until"] == only["first_use_until"] == again["first_use_until"]
    assert key["request_ref"] == only["request_ref"] == again["request_ref"]
    with barrier(lab, "received", rollback=True) as guard:
        guard.rollback()
        _lose(lab, "command-before", lambda: lab.a.send(key, body=body, run_id=identifier, timeout=0.55))
    _lookups(lab, key, "reserved")
    _lose(lab, "command-after", lambda: lab.a.send(key, body=body, run_id=identifier, timeout=0.55))
    _lookups(lab, key, "accepted")
    summary = check(lab.b.register(binding, ticket=ticket), 200)
    assert "request_key" not in summary and summary["status"] == "accepted"
    resolved = summary["run_id"]
    proof = lab.proof(resolved)
    replay = check(lab.b.send(key, body=body, run_id=identifier), 200 if op == "cancel" else 202)
    assert replay["run"]["id"] == resolved and proof == lab.proof(resolved)
    assert sum(receipt[0] == key["request_ref"] for receipt in proof["receipts"]) == 1
    with Session(lab.engine) as reader:
        assert reader.scalar(sa.select(sa.func.count()).select_from(RunRequest)) == before + 1
    abandoned = lab.b.reserve(binding)
    _lose(lab, "abandon", lambda: lab.a.call(f"/request-keys/{abandoned['request_ref']}:abandon", headers={"Run-Operation": op}, timeout=0.55))
    _lookups(lab, abandoned, "closed_unused")


@pytest.mark.parametrize("op", ["message", "interaction", "cancel", "retry"])
def test_expiry_boundaries_cover_first_use_and_accepted_replay(lab: Lab, op: str) -> None:
    binding, body = _intent(lab, op)
    identifier = binding.get("run_id", "")
    response = 200 if op == "cancel" else 202
    expired = lab.a.reserve(binding)
    shorten(lab, expired["request_ref"], -0.001)
    check(lab.a.send(expired, body=body, run_id=identifier), 410, "REQUEST_KEY_CLOSED")
    check(lab.b.send(expired, body=body, run_id=identifier, role="foreign"), 404)
    assert lab.host(lambda db: maintenance.seal_expired(db, GENER)) == 1
    _lookups(lab, expired, "closed_unused")
    row = lab.a.reserve(binding)
    result = check(lab.b.send(row, body=body, run_id=identifier), response)
    issued = state(lab, row["request_ref"])
    assert issued["first_until"] - issued["issued_at"] == timedelta(minutes=10)
    assert issued["replay_until"] - issued["issued_at"] == timedelta(days=1)
    # Move the complete accepted window just before/after the replay boundary.
    for delta in (3, -0.001):
        with Session(lab.engine) as db, db.begin():
            old = db.get_one(RunRequest, row["request_ref"])
            old.replay_until = db.execute(sa.select(sa.func.clock_timestamp(type_=sa.DateTime(timezone=True)))).scalar_one() + timedelta(seconds=delta)
            old.issued_at = old.replay_until - timedelta(days=1)
            old.first_until = old.issued_at + timedelta(minutes=10)
            old.accepted_at = old.issued_at + timedelta(seconds=15)
        if delta > 0:
            assert check(lab.a.send(row, body=body, run_id=identifier), response) == result
            _lookups(lab, row, "accepted")
        else:
            _lookups(lab, row, "closed_accepted")
            check(lab.a.send(row, body=body, run_id=identifier), 410, "REQUEST_KEY_CLOSED")
            check(lab.a.register(binding, ticket=row["ticket"]), 410, "REQUEST_KEY_CLOSED")
            check(lab.b.send(row, body=body, role="foreign", run_id=identifier), 404)
        # A retry with no mutable fields changes its target instead.
        altered = dict(body)
        alt_id = identifier
        if op == "message":
            altered = lab.create_body(binding, "different")
        elif op == "interaction":
            altered["response"] = {}
        elif op == "cancel":
            altered["reason_code"] = "superseded"
        else:
            alt_id = lab.create()["id"]
        if delta > 0:
            check(lab.b.send(row, body=altered, run_id=alt_id), 409, "IDEMPOTENCY_KEY_REUSED")
        else:
            check(lab.b.send(row, body=altered, run_id=alt_id), 410, "REQUEST_KEY_CLOSED")
    assert check(lab.a.lookup(row, abandon=True), 200)["status"] == "closed_accepted"


def test_response_lost_to_process_death_after_cancel_commit(lab: Lab) -> None:
    run = lab.wait(lab.create("draft"))
    row = lab.a.reserve(_cancel(run["id"]))
    lab.a.observed.clear()
    lab.a.hold.clear()
    with ThreadPoolExecutor(1) as pool:
        call = pool.submit(lab.a.send, row, run_id=run["id"])
        assert lab.a.observed.wait(5)
        proof = lab.proof(run["id"])
        assert proof["status"] == "cancelled" and proof["waits"][0][1] == "cancelled"
        lab.a.process.kill()
        lab.a.process.join(10)
        with pytest.raises(httpx.TransportError):
            call.result()
    lab.a.stop(kill=True)
    _lookups(lab, row, "accepted")
    check(lab.b.send(row, run_id=run["id"]), 200)
    assert lab.proof(run["id"]) == proof
    lab.a.start()
    linked = lab.create("draft")
    assert linked["thread_id"] == run["thread_id"] and linked["id"] != run["id"]


def test_midnight_serializes_first_registration_with_day_closure(lab: Lab) -> None:
    with Session(lab.engine) as db, db.begin():
        now = db.execute(sa.select(sa.func.clock_timestamp(type_=sa.DateTime(timezone=True)))).scalar_one().astimezone(UTC)
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        yesterday = now.date() - timedelta(days=1)
        db.get_one(RunIssuer, 1).open_day = yesterday
    shift = int((midnight - now).total_seconds())
    lab.record("utc-offset", seconds_before=shift - 20, seconds_after=shift + 2)
    lab.shift.value = shift - 20
    binding = lab.message()
    try:
        row = lab.b.reserve(binding)
        unseen = lab.a.ticket()
        queued = lab.a.ticket()
        before = lab.b.ticket()
        after = lab.a.ticket()
        with ThreadPoolExecutor(2) as pool, barrier(lab, "reservation") as guard:
            pending = pool.submit(lab.a.register, binding, ticket=before)
            first_pid = blocked(lab, lab.a)
            check(lab.b.lookup({"ticket": before}, original=True), 404)
            lab.shift.value = shift + 2
            close = pool.submit(lab.host, lambda db: maintenance.advance_day(db, GENER))
            blocked(lab, None, first_pid)
            with lab.engine.connect() as observer:
                assert observer.scalar(sa.select(RunIssuer.open_day)) == yesterday
            guard.rollback()
            won = check(pending.result(), 201)
            assert close.result() == now.date()
        original = check(lab.b.register(binding, ticket=before), 200)
        assert original["request_key"] == won["request_key"]
        assert check(lab.a.register(binding, ticket=row["ticket"]), 200)["first_use_until"] == row["first_use_until"]
        _lookups(lab, row, "reserved")
        check(lab.a.send(row, body=lab.create_body(binding)), 202)
        check(lab.b.lookup({"ticket": unseen}, original=True), 404)
        for ticket in (unseen, after):
            check(lab.b.register(binding, ticket=ticket), 410, "RESERVATION_BATCH_CLOSED")
        # Reverse the lock acquisition. Here the first INSERT has not started.
        with ThreadPoolExecutor(1) as pool, lab.engine.begin() as owner:
            owner.execute(sa.select(RunIssuer.id).with_for_update())
            lab.shift.value = shift - 20
            pending = pool.submit(lab.b.register, binding, ticket=queued)
            blocked(lab, lab.b)
            lab.shift.value = shift + 2
            owner.commit()
            check(pending.result(), 410, "RESERVATION_BATCH_CLOSED")
        check(lab.b.lookup({"ticket": queued}, original=True), 404)
        with Session(lab.engine) as db:
            assert db.get_one(RunRequest, row["request_ref"]).batch == yesterday
            assert db.get_one(RunRequest, won["request_ref"]).batch == yesterday
        check(lab.a.lookup(won, abandon=True), 200)
    finally:
        lab.shift.value = 0
        lab.host(lambda db: maintenance.advance_day(db, GENER))


def test_drain_quarantine_and_restore_epoch(lab: Lab) -> None:
    binding = lab.message()
    existing = lab.create()
    key = lab.a.reserve(binding)
    cancel = lab.b.reserve(_cancel(existing["id"]))

    def set_gate(**kw: Any) -> None:
        with lab.engine.begin() as db:
            db.execute(sa.update(RunIssuer).values(**kw))

    try:
        for change in ({"mode": "quarantine"}, {"mode": "open", "generation": "another-epoch"}):
            set_gate(**change)
            check(lab.b.call("/reservation-tickets"), 503)
            check(lab.b.lookup(key), 503)
            check(lab.a.lookup(key, original=True), 503)
            check(lab.a.send(key, body=lab.create_body(binding)), 503)
            check(lab.a.send(cancel, run_id=existing["id"]), 503)
            check(lab.b.read(existing["id"]), 503)
            assert state(lab, key["request_ref"])["recoverable"]
            assert lab.proof(existing["id"])["status"] == "queued"
        set_gate(mode="drain", generation=GENER)
        check(lab.b.register(binding), 503)
        check(lab.b.send(key, body=lab.create_body(binding)), 503)
        _lookups(lab, key, "reserved")
        check(lab.a.lookup(key, abandon=True), 200)
        check(lab.b.send(cancel, run_id=existing["id"]), 200)
        check(lab.a.send(lab.b.reserve(_cancel(existing["id"])), run_id=existing["id"]), 200)
        assert lab.proof(existing["id"])["status"] == "cancelled"
    finally:
        set_gate(mode="open", generation=GENER)


def test_both_digest_versions_use_the_original_identity_and_fail_closed(lab: Lab) -> None:
    binding = lab.message()
    body = lab.create_body(binding)
    for version, issuer, reader in ((1, lab.a, lab.b), (2, lab.b, lab.a)):
        key = issuer.reserve(binding)
        with Session(lab.engine) as db, db.begin():
            row = db.get_one(RunRequest, key["request_ref"])
            assert row.key_version == f"v{version}" and row.canonical_version == version
            row.canonical_version = 999
        check(reader.send(key, body=body), 503)
        with Session(lab.engine) as db, db.begin():
            row = db.get_one(RunRequest, key["request_ref"])
            assert not row.run_id
            row.canonical_version = version
        run = check(reader.send(key, body=body), 202)
        assert check(issuer.send(key, body=body), 202) == run
        check(issuer.send(key, body=lab.create_body(binding, "changed")), 409, "IDEMPOTENCY_KEY_REUSED")
        proof = lab.proof(run["run"]["id"])
        with Session(lab.engine) as db, db.begin():
            row = db.get_one(RunRequest, key["request_ref"])
            row.key_version = "retired"
        check(reader.send(key, body=body), 503)
        _lookups(lab, key, "accepted")
        assert lab.proof(run["run"]["id"]) == proof


def test_open_key_quota_has_distinct_cancel_capacity(lab: Lab) -> None:
    from api.run_platform.reservations import MAX_OPEN_PER_OPERATION

    identifier = lab.create()["id"]
    binding = lab.message()
    with Session(lab.engine) as db:
        actor = db.get_one(Run, identifier).actor_ref
        used = db.scalar(
            sa.select(sa.func.count())
            .select_from(RunRequest)
            .where(
                RunRequest.actor_ref == actor, RunRequest.operation == "message", RunRequest.first_until > sa.func.clock_timestamp(), RunRequest.closed_at.is_(None), RunRequest.accepted_at.is_(None)
            )
        )
    assert used is not None
    keys = [lab.a.reserve(binding) for _ in range(MAX_OPEN_PER_OPERATION - 1 - used)]
    assert keys
    a, b = race(lambda: lab.a.register(binding), lambda: lab.b.register(binding))
    assert sorted([a.status_code, b.status_code]) == [201, 429]
    keys.append(a.json() if a.status_code == 201 else b.json())
    check(lab.a.register(binding), 429)
    assert check(lab.b.register(binding, ticket=keys[0]["ticket"]), 200)["request_ref"] == keys[0]["request_ref"]
    check(lab.b.send(lab.a.reserve(_cancel(identifier)), run_id=identifier), 200)
    for key in keys:
        check(lab.b.lookup(key, abandon=True), 200)
    check(lab.a.register(binding), 201)


def _mode(lab: Lab, mode: str) -> None:
    with lab.engine.begin() as db:
        db.execute(sa.update(RunIssuer).values(mode=mode))


def test_erase_closes_alias_keys_before_forgetting_private_data(lab: Lab) -> None:
    binding = lab.message("draft")
    key = lab.a.reserve(binding)
    created = check(lab.b.send(key, body=lab.create_body(binding)), 202)["run"]
    wait = lab.wait(created)
    identifier = wait["id"]
    response, body = _answer(wait)
    submit = lab.a.reserve(response)
    pending = check(lab.b.send(submit, body=body, run_id=identifier), 202)["run"]
    prior = lab.proof(identifier)["waits"][0][2]
    later = lab.wait(pending, prior)
    unused = [lab.a.reserve(binding), lab.b.reserve(lab.message("session", created["thread_id"])), lab.b.reserve(_answer(later)[0])]
    with pytest.raises(Refused, match="RUN_CONTROL_PLANE_UNAVAILABLE"):
        lab.host(lambda db: maintenance.erase_closed_scope(db, GENER, created["thread_id"]))
    try:
        _mode(lab, "drain")
        with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
            lab.host(lambda db: maintenance.erase_closed_scope(db, GENER, created["thread_id"]))
        check(lab.b.send(lab.a.reserve(_cancel(identifier)), run_id=identifier), 200)
        with lab.engine.begin() as db:
            db.execute(sa.update(RunRequest).where(RunRequest.id == submit["request_ref"]).values(hold=True))
        with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
            lab.host(lambda db: maintenance.erase_closed_scope(db, GENER, created["thread_id"]))
        with lab.engine.begin() as db:
            db.execute(sa.update(RunRequest).where(RunRequest.id == submit["request_ref"]).values(hold=False))
        for _ in range(2):
            lab.host(lambda db: maintenance.erase_closed_scope(db, GENER, created["thread_id"]))
        for row in unused:
            _lookups(lab, row, "closed_unused")
        _lookups(lab, key, "accepted")
        _lookups(lab, submit, "accepted")
    finally:
        _mode(lab, "open")
    with Session(lab.engine) as reader:
        run = reader.get_one(Run, identifier)
        assert run.payload is None and reader.get_one(CanvasScope, run.scope_id).frozen
        for interaction in reader.scalars(sa.select(RunInteraction).where(RunInteraction.run_id == identifier)):
            assert interaction.response is None and interaction.checkpoint == {"redacted": True}
    check(lab.b.send(unused[0], body=lab.create_body(binding)), 410)
    check(lab.a.send(key, body=lab.create_body(binding)), 202)
    assert lab.proof(identifier)["status"] == "cancelled"
    check(lab.b.send(lab.a.reserve(binding), body=lab.create_body(binding)), 409, "TARGET_REVISION_CONFLICT")
    assert lab.create()["id"] != identifier


def test_reclaim_only_closed_past_each_retention_fence(lab: Lab) -> None:
    binding = lab.message()
    used = lab.b.reserve(binding)
    active = lab.a.reserve(binding)
    unused = lab.b.reserve(binding)
    identifier = check(lab.a.send(used, body=lab.create_body(binding)), 202)["run"]["id"]
    running = check(lab.b.send(active, body=lab.create_body(binding)), 202)["run"]["id"]
    check(lab.b.send(lab.a.reserve(_cancel(identifier)), run_id=identifier), 200)
    check(lab.a.lookup(unused, abandon=True), 200)
    checked = [used, active, unused]
    # Move only test records into a prior *closed* issuer batch. Re-encode
    # the original tickets with their original nonce to model a late caller.
    from cryptography.fernet import Fernet

    from api.run_platform.commands import canonical, decode
    from api.run_platform.tickets import KeyMaterial, Keyring

    ring = Keyring(GENER, "v2", {name: KeyMaterial(Fernet(box), mac) for name, (box, mac) in lab.options["keys"].items()})
    with Session(lab.engine) as db, db.begin():
        now = db.execute(sa.select(sa.func.clock_timestamp(type_=sa.DateTime(timezone=True)))).scalar_one().astimezone(UTC)
        for ref in checked:
            row = db.get_one(RunRequest, ref["request_ref"])
            row.issued_at = now - timedelta(days=8)
            row.batch = row.issued_at.date()
            version, token = ref["ticket"].split(".")
            box = ring.material(version).box
            ticket = decode(box.decrypt(token.encode()))
            ticket["ticket"][4] = row.batch.isoformat()
            ref["ticket"] = version + "." + box.encrypt(canonical(ticket)).decode()
            lab.hide(ref["ticket"])
            assert ring.original(ref["ticket"], row.actor_ref).nonce == row.reservation_id
            row.first_until = row.issued_at + timedelta(minutes=10)
            row.replay_until = row.issued_at + timedelta(days=1)
            row.retain_until = row.issued_at + timedelta(days=7)
            if ref is unused:
                row.closed_at = row.issued_at + timedelta(seconds=1)
                row.hold = True
            else:
                row.accepted_at = row.issued_at + timedelta(seconds=2)
        db.get_one(RunIssuer, 1).retain_until = now + timedelta(days=1)
    try:
        assert lab.host(lambda db: maintenance.collect_receipts(db, GENER)) == 0
        with lab.engine.begin() as conn:
            conn.execute(sa.update(RunIssuer).values(retain_until=now))
        assert lab.host(lambda db: maintenance.collect_receipts(db, GENER)) == 0
        _lookups(lab, used, "closed_accepted")
        _lookups(lab, unused, "closed_unused")
        with Session(lab.engine) as db, db.begin():
            db.get_one(Run, identifier).terminal_at = now - timedelta(hours=49)
            db.get_one(RunRequest, unused["request_ref"]).hold = False
        with lab.engine.connect() as owner:
            owner.execute(sa.select(RunRequest.id).where(RunRequest.id == used["request_ref"]).with_for_update())
            assert lab.host(lambda db: maintenance.collect_receipts(db, GENER)) == 1
            _lookups(lab, used, "closed_accepted")
        assert lab.host(lambda db: maintenance.collect_receipts(db, GENER)) == 1
        assert lab.host(lambda db: maintenance.collect_receipts(db, GENER)) == 0
        for removed in (used, unused):
            check(lab.b.send(removed, body=lab.create_body(binding)), 404)
            check(lab.a.register(binding, ticket=removed["ticket"]), 410, "RESERVATION_BATCH_CLOSED")
            check(lab.a.lookup(removed), 404)
            check(lab.b.lookup(removed, original=True), 404)
        _lookups(lab, active, "closed_accepted")
        assert lab.proof(running)["status"] == "queued"
        assert lab.create()["id"] not in {identifier, running}
    finally:
        with lab.engine.begin() as conn:
            conn.execute(sa.update(RunIssuer).values(retain_until=now))


@pytest.mark.parametrize("phase", ["before", "after"])
@pytest.mark.parametrize("kill", [False, True], ids=["resume", "exit"])
def test_api_stops_at_each_decision_boundary_without_notifications(lab: Lab, phase: str, kill: bool) -> None:
    # Eight independent transactions on one API. None can reach a model, a
    # business worker, or a notification publisher. The peer never goes down.
    before = phase == "before"
    a, b = lab.a, lab.b
    bind = lab.message()
    ticket = a.ticket()
    abandoned = a.reserve(bind)
    jobs: list[Callable[[], httpx.Response]] = [
        lambda: a.register(bind, ticket=ticket),
        lambda: a.lookup(abandoned, abandon=True),
    ]
    refs = [abandoned["request_ref"]]
    commands = []
    existing: dict[str, dict[str, Any]] = {}
    for op in ("message", "interaction", "retry", "queued", "waiting", "requeued"):
        if op in {"message", "interaction", "retry"}:
            binding, body = _intent(lab, op)
        else:
            run = lab.create()
            if op != "queued":
                run = lab.wait(run)
            if op == "requeued":
                answer, values = _answer(run)
                run = check(b.send(b.reserve(answer), run_id=run["id"], body=values), 202)["run"]
            binding, body = _cancel(run["id"]), {"reason_code": "user_requested"}
        key = a.reserve(binding)
        identifier = binding.get("run_id", "")
        if identifier:
            existing[identifier] = lab.proof(identifier)
        refs.append(key["request_ref"])
        commands.append((op, key, body, identifier))

        def send(row: dict[str, Any] = key, data: dict[str, Any] = body, rid: str = identifier) -> httpx.Response:
            return a.send(row, body=data, run_id=rid)

        jobs.append(send)

    def all_at_boundary() -> None:
        # Count actual blocked backend PIDs before commit, and committed rows
        # (on another connection) plus no ACK after commit.
        deadline = time.monotonic() + 4
        with lab.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as db:
            while time.monotonic() < deadline:
                if before:
                    pids = list(
                        db.scalars(
                            sa.text("SELECT pid FROM pg_stat_activity WHERE datname=current_database() AND application_name=:n AND wait_event_type='Lock' AND wait_event='advisory'"), {"n": a.name}
                        )
                    )
                    if len(pids) == len(jobs):
                        lab.record("precommit-pids", pids=pids, pid=a.process.pid)
                        return
                else:
                    count = db.scalar(sa.select(sa.func.count()).select_from(RunRequest).where(RunRequest.id.in_(refs), sa.or_(RunRequest.accepted_at.is_not(None), RunRequest.closed_at.is_not(None))))
                    if count == len(refs) and a.observed.is_set() and b.lookup({"ticket": ticket}, original=True).status_code == 200:
                        lab.record("postcommit-missing-replies", commands=count, registration=1, pid=a.process.pid)
                        return
                time.sleep(0.01)
        raise AssertionError("Not all transactions reached the selected boundary")

    pid = a.process.pid
    assert pid and a.process.is_alive()
    stopped = False
    a.observed.clear()
    if not before:
        a.hold.clear()
    with ThreadPoolExecutor(len(jobs)) as pool, barrier(lab, "all") as guard:
        if not before:
            guard.rollback()
        futures = [pool.submit(job) for job in jobs]
        try:
            all_at_boundary()
            assert not any(f.done() for f in futures)
            if kill:
                a.process.kill()
                a.process.join(timeout=5)
                assert not a.process.is_alive()
            elif hasattr(signal, "SIGSTOP"):
                os.kill(pid, signal.SIGSTOP)
                stopped = True
                observed, info = os.waitpid(pid, os.WUNTRACED)
                assert observed == pid and os.WIFSTOPPED(info)
            lab.record("process-fault", pid=pid, native="kill" if kill else "suspend" if stopped else "wire/sql-pause", phase=phase)
            guard.rollback()
            if before:
                check(b.lookup({"ticket": ticket}, original=True), 404)
                _lookups(lab, abandoned, "reserved")
                for ident, proof in existing.items():
                    assert lab.proof(ident) == proof
                for _, row, _, _ in commands:
                    _lookups(lab, row, "reserved")
            else:
                _lookups(lab, abandoned, "closed_unused")
                for _, row, _, _ in commands:
                    _lookups(lab, row, "accepted")
        finally:
            if stopped:
                os.kill(pid, signal.SIGCONT)
            if not kill:
                a.hold.set()
        for index, future in enumerate(futures):
            if kill:
                with pytest.raises(httpx.TransportError):
                    future.result()
            else:
                expected = [201, 200, 202, 202, 202, 200, 200, 200]
                check(future.result(), expected[index])
    if kill:
        a.stop(kill=True)
    aborted = before and kill
    registered = check(b.register(bind, ticket=ticket), 201 if aborted else 200)
    _lookups(lab, registered | {"ticket": ticket}, "reserved")
    check(b.lookup(registered, abandon=True), 200)
    assert check(b.lookup(abandoned, abandon=True), 200)["status"] == "closed_unused"
    for op, row, body, identifier in commands:
        old = state(lab, row["request_ref"])
        assert bool(old["accepted_at"]) != aborted
        result = check(b.send(row, body=body, run_id=identifier), 200 if row["operation"] == "cancel" else 202)["run"]
        facts = lab.proof(result["id"])
        assert len([r for r in facts["receipts"] if r[0] == row["request_ref"]]) == 1
        if row["operation"] == "cancel":
            assert facts["status"] == "cancelled" and facts["events"].count("run.cancel_requested") == 1
            assert facts["events"].count("interaction.submitted") == int(op == "requeued")
            assert facts["events"].count("run.started") == int(op != "queued")
    if kill:
        a.start()
    for _, row, _, _ in commands:
        assert check(a.lookup(row, original=True), 200)["status"] == "accepted"


def test_logout_relogin_and_same_name_replacement_do_not_transfer_authority(lab: Lab) -> None:
    actor = "retiring"
    uid, marker = lab.people[actor]
    successor = lab.people["successor"][0]
    target = uuid4().hex

    def create_workspace(tenant: str, identifier: str) -> None:
        with Session(lab.engine) as db, db.begin():
            db.add(UserCanvas(id=identifier, user_id=tenant, title="Identical visible title", dsl=graph()))

    create_workspace(uid, target)
    binding = lab.message("draft")
    binding["target"]["id"] = target
    key = lab.a.reserve(binding, actor)
    pending = lab.b.reserve(binding, actor)
    run = check(lab.b.send(key, role=actor, body=lab.create_body(binding)), 202)["run"]
    cancel = lab.a.reserve(_cancel(run["id"]), actor)
    fresh = new_session_marker()
    with Session(lab.engine) as db, db.begin():
        db.get_one(User, uid).access_token = fresh
    check(lab.b.lookup(key, role=actor), 401)
    check(lab.a.send(cancel, role=actor, run_id=run["id"]), 401)
    manager = SessionLoginManager(lab.options["jwt"], token_url="/unused")
    jwt = manager.create_access_token(data={"sub": uid, "jti": session_id(fresh)})
    lab.hide(jwt)
    lab.a.tokens[actor] = jwt
    result = check(lab.a.lookup(key, role=actor, original=True), 200)
    assert result["run_id"] == run["id"]
    check(lab.a.send(cancel, role=actor, run_id=run["id"]), 200)
    _mode(lab, "drain")
    try:
        lab.host(lambda db: maintenance.erase_closed_scope(db, GENER, run["thread_id"]))
    finally:
        _mode(lab, "open")
    assert state(lab, pending["request_ref"])["closed_at"]
    with Session(lab.engine) as db, db.begin():
        db.delete(db.get_one(UserCanvas, target))
    check(lab.a.lookup(pending, role=actor), 404)
    check(lab.a.lookup(key, role=actor, original=True), 404)
    with Session(lab.engine) as db, db.begin():
        db.execute(sa.delete(UserTenant).where(UserTenant.user_id == uid))
        db.delete(db.get_one(User, uid))
        db.flush()
        db.get_one(User, successor).email = uid + "@test.invalid"
    check(lab.a.lookup(pending, role=actor), 401)
    check(lab.a.lookup(key, role="successor"), 404)
    check(lab.b.lookup(key, role="successor", original=True), 404)
    check(lab.a.send(key, role="successor", body=lab.create_body(binding)), 404)
    other = uuid4().hex
    create_workspace(successor, other)
    binding["target"]["id"] = other
    allowed = lab.b.reserve(binding, "successor")
    assert check(lab.a.send(allowed, role="successor", body=lab.create_body(binding)), 202)["run"]["id"] != run["id"]


def test_wait_revision_frozen_checkpoint_and_real_expiry_while_writing(lab: Lab) -> None:
    prior = lab.wait(lab.create(), lifetime=timedelta(seconds=2.5))
    identifier = prior["id"]
    binding, answer = _answer(prior)
    for diff in ({"revision": 2}, {"interaction_id": "absent"}):
        row = lab.a.reserve(binding | diff)
        check(lab.b.send(row, body=answer | diff, run_id=identifier), 409, "INTERACTION_STATE_CONFLICT")
        _lookups(lab, row, "reserved")
    key = lab.a.reserve(binding)
    with Session(lab.engine) as db, db.begin():
        wait = db.get_one(RunInteraction, binding["interaction_id"])
        checkpoint = wait.checkpoint
        wait.checkpoint = checkpoint | {"occurrence": 5}
        deadline = wait.expires_at
    check(lab.a.send(key, body=answer, run_id=identifier), 503)
    check(lab.b.read(identifier), 503)
    with Session(lab.engine) as db, db.begin():
        db.get_one(RunInteraction, binding["interaction_id"]).checkpoint = checkpoint
    with ThreadPoolExecutor(1) as pool, barrier(lab, "event") as guard:
        result = pool.submit(lab.b.send, key, body=answer, run_id=identifier)
        blocked(lab, lab.b)
        cross(guard, deadline)
        guard.rollback()
        check(result.result(), 410, "INTERACTION_EXPIRED")
    _lookups(lab, key, "reserved")
    assert lab.proof(identifier)["status"] == "waiting_input"
    assert lab.host(lambda db: maintenance.settle_ownerless(db, GENER, identifier, expected_version=4, waiting=(binding["interaction_id"], 1)))
    check(lab.b.send(key, body=answer, run_id=identifier), 410, "INTERACTION_EXPIRED")
    proof = lab.proof(identifier)
    assert proof["reason"] == "expired" and proof["waits"][0][1] == "expired" and proof["waits"][0][2] is None


def test_deletion_of_a_v1_session_does_not_delete_any_admission_receipt(lab: Lab) -> None:
    thread = _session(lab)
    binding = lab.message("session", thread)
    key = lab.a.reserve(binding)
    run = check(lab.b.send(key, body=lab.create_body(binding)), 202)["run"]
    cancel = lab.a.reserve(_cancel(run["id"]))
    before = lab.proof(run["id"])
    with Session(lab.engine) as db, db.begin():
        db.delete(db.get_one(API4Conversation, thread))
    check(lab.b.send(cancel, run_id=run["id"]), 404)
    check(lab.b.send(key, body=lab.create_body(binding)), 404)
    check(lab.b.lookup(key, original=True), 404)
    assert lab.proof(run["id"]) == before

    async def absent(db: AsyncSession, subject: Run) -> bool:
        return subject.id == run["id"] and await db.get(API4Conversation, thread) is None

    assert lab.host(lambda db: maintenance.settle_ownerless(db, GENER, run["id"], expected_version=2, waiting=None, revoked=absent))
    assert state(lab, cancel["request_ref"])["accepted_at"] is None
    assert lab.proof(run["id"])["reason"] == "revoked"


def test_old_logical_backup_cannot_reissue_or_consume_on_a_new_host_epoch(lab: Lab) -> None:
    """Restore the pilot slice from before a registration and two acceptances.

    The external restore owner changes the host generation before serving.
    This exercises the refusal on an actual stale open ledger, not automatic
    detection of a database rollback by a host that kept its old configuration.
    """
    binding = lab.message()
    stored = lab.a.reserve(binding)
    later = lab.a.ticket()
    with scratch_database(lab.evidence / "stale-backup") as restored:
        with lab.engine.connect().execution_options(isolation_level="REPEATABLE READ") as snapshot, restored.begin() as dest:
            for model, condition in (
                (User, User.id == lab.owner),
                (Tenant, Tenant.id == lab.owner),
                (UserTenant, UserTenant.user_id == lab.owner),
                (UserCanvas, UserCanvas.id == lab.agent),
                (UserCanvasVersion, UserCanvasVersion.id == lab.version),
                (RunIssuer, RunIssuer.id == 1),
                (RunRequest, RunRequest.id == stored["request_ref"]),
            ):
                table = Base.metadata.tables[f"usr_ai.{model.__tablename__}"]
                values = snapshot.execute(sa.select(table).where(condition)).mappings().one()
                dest.execute(sa.insert(table), dict(values))
        missing = check(lab.b.register(binding, ticket=later), 201) | {"ticket": later}
        for key in (stored, missing):
            run = check(lab.a.send(key, body=lab.create_body(binding)), 202)["run"]
            _lookups(lab, key, "accepted")
            assert lab.proof(run["id"])["status"] == "queued"

        # Only the new child receives the destination URL and the out-of-band
        # generation. The original two hosts keep their own committed state.
        alternate = lab.options | {"url": restored.url.render_as_string(hide_password=False), "generation": "after-restore"}
        with patch.object(lab, "options", alternate):
            child = Replica(lab, "v2")
        try:
            check(child.call("/reservation-tickets"), 503)
            for key in (stored, missing):
                check(child.register(binding, ticket=key["ticket"]), 503)
                check(child.lookup(key, original=True), 503)
                check(child.lookup(key), 503)
                check(child.send(key, body=lab.create_body(binding)), 503)
                _lookups(lab, key, "accepted")
        finally:
            child.stop()
        with Session(restored) as reader:
            gate = reader.get_one(RunIssuer, 1)
            assert gate.generation == GENER and gate.mode == "open"
            saved = reader.scalars(sa.select(RunRequest)).one()
            assert saved.id == stored["request_ref"] and saved.accepted_at is saved.closed_at is None
            assert reader.get(RunRequest, missing["request_ref"]) is None
            for empty in (CanvasScope, Run, RunEvent, RunOutbox):
                assert reader.scalar(sa.select(sa.func.count()).select_from(empty)) == 0
            lab.record("stale-backup", restored_open_gate=True, reservations=1, accepted=0, runs=0)


@pytest.mark.parametrize("op", ["message", "interaction", "retry", "cancel"])
def test_sealed_receipt_obeys_issuer_and_bound_run_retention(lab: Lab, op: str) -> None:
    """An abandoned key has no result Run FK but may have a live original Run."""
    run = lab.wait(lab.create())
    binding = lab.message()
    if op == "interaction":
        binding, _ = _answer(run)
    elif op != "message":
        binding = {"operation": op, "run_id": run["id"]}
    key = lab.b.reserve(binding)
    check(lab.a.lookup(key, abandon=True), 200)
    ref = key["request_ref"]
    with Session(lab.engine) as db, db.begin():
        cutoff = db.execute(sa.select(sa.func.clock_timestamp(type_=sa.DateTime(timezone=True)))).scalar_one()
        record = db.get_one(RunRequest, ref)
        assert record.run_id is None
        record.issued_at = cutoff - timedelta(days=7)
        record.batch = record.issued_at.date()
        record.first_until = record.issued_at + timedelta(minutes=10)
        record.closed_at = record.issued_at + timedelta(seconds=1)
        record.replay_until = record.issued_at + timedelta(days=1)
        record.retain_until = cutoff

    # Set just the maintenance clock to hit the exact microsecond. Use real
    # PostgreSQL for the closed batch, joins, locking and conditional deletion.
    def collect(offset: int) -> int:
        instant = cutoff + timedelta(microseconds=offset)
        with patch.object(maintenance, "clock", return_value=instant):
            return lab.host(lambda db: maintenance.collect_receipts(db, GENER))

    assert collect(-1) == 0
    if op != "message":
        assert collect(0) == 0
        check(lab.b.send(lab.a.reserve(_cancel(run["id"])), run_id=run["id"]), 200)
        assert collect(1) == 0
        with Session(lab.engine) as db, db.begin():
            db.get_one(Run, run["id"]).terminal_at = cutoff - timedelta(hours=48) + timedelta(microseconds=1)
        assert collect(0) == 0
    assert check(lab.b.lookup(key), 200)["status"] == "closed_unused"
    assert collect(int(op != "message")) == 1
    assert collect(2) == 0
    check(lab.a.lookup(key), 404)
