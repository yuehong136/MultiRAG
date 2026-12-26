"""An Agent stays while somebody still needs what its reliable runs have to say."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.apps.restful_apis import agent_api
from api.db.db_models import User, UserCanvas
from api.db.run_models import Run, RunCommand
from api.identity.legacy_owner import principal_from_legacy_owner_context
from api.identity.principal import AuthenticationSource, Principal
from api.run_platform.commands import Refused
from api.run_platform.execution import Sessions
from tests.support.run_bench import Bench, bench, small

pytestmark = pytest.mark.integration

LAPS = 20


@pytest.fixture(scope="module")
def b(tmp_path_factory: pytest.TempPathFactory, postgres_service: None) -> Iterator[Bench]:
    with bench(tmp_path_factory.mktemp("deletion")) as value:
        yield value


async def principal(b: Bench, db: AsyncSession, user_id: str | None = None) -> Principal:
    person = await db.get(User, user_id or b.owner)
    assert person is not None
    found = await db.run_sync(lambda sync: principal_from_legacy_owner_context(sync, person, AuthenticationSource.WEB_SESSION))
    assert found is not None
    return found


async def delete(b: Bench, sessions: Sessions, agent: str) -> dict[str, Any]:
    async with sessions() as db:
        caller = await principal(b, db)
        await db.rollback()
        response = await agent_api.rm(agent, db, caller)
    body: dict[str, Any] = json.loads(bytes(response.body))
    return body


def exists(b: Bench, agent: str) -> bool:
    with Session(b.engine) as reader:
        return reader.get(UserCanvas, agent) is not None


def command(run: Run, state: str) -> RunCommand:
    values = {"id": uuid4().hex, "tenant_id": run.tenant_id, "run_id": run.id, "account_ref": "bank-1", "operation": "pay", "business_key": uuid4().hex}
    ended = None if state == "open" else run.created_at
    return RunCommand(**values, args_digest="a", policy_revision="1", state=state, created_at=run.created_at, settled_at=ended)


def test_an_agent_stays_until_every_run_has_ended(b: Bench) -> None:
    target = b.canvas(small())
    agent, first, second = target["id"], b.start(target), b.start(target)

    def attempt() -> dict[str, Any]:
        return b.hosted(lambda sessions: delete(b, sessions, agent))

    refused = attempt()
    assert refused["retcode"] != 0 and refused["data"] == {"running": 2, "unsettled": 0} and "2 unfinished" in refused["retmsg"]
    assert b.cancel(first) == "cancelled" and attempt()["data"] == {"running": 1, "unsettled": 0}
    assert b.cancel(second) == "cancelled"
    # The Run itself is over, but what it did is not known.
    for state, open_ended in (("unknown", 1), ("conflict", 1), ("applied", 0), ("not_applied", 0), ("withdrawn", 0)):
        with Session(b.engine) as db, db.begin():
            db.execute(sa.delete(RunCommand).where(RunCommand.run_id == first))
            db.add(command(b.run(first), state))
        if open_ended:
            assert attempt()["data"] == {"running": 0, "unsettled": 1} and exists(b, agent)
    assert exists(b, agent) and attempt()["data"] is True and not exists(b, agent)
    # What happened stays on record.
    assert b.run(first).terminal_at is not None


def test_runs_of_another_member_count_and_another_agent_does_not(b: Bench) -> None:
    target, other = b.canvas(small()), b.canvas(small())
    held = b.start(target)
    b.start(other)
    b.update(Run, Run.id == held, actor_ref="somebody-else")
    assert b.hosted(lambda sessions: delete(b, sessions, target["id"]))["data"] == {"running": 1, "unsettled": 0}
    b.update(Run, Run.id == held, status="failed", terminal_at=sa.func.clock_timestamp())
    assert b.hosted(lambda sessions: delete(b, sessions, target["id"]))["data"] is True
    assert exists(b, other["id"])


@pytest.mark.parametrize("first", ["run", "deletion"])
def test_an_agent_is_never_deleted_under_a_new_run(b: Bench, monkeypatch: pytest.MonkeyPatch, first: str) -> None:
    async def run_first(sessions: Sessions, target: dict[str, Any]) -> None:
        async with sessions() as db, db.begin():
            run_id = await b.creating(db, target)
            deletion = asyncio.create_task(delete(b, sessions, target["id"]))
            # It has already found the Agent free, because this Run is not committed yet.
            assert await b.blocked(deletion)
        assert (await deletion)["data"] == {"running": 1, "unsettled": 0}
        assert exists(b, target["id"]) and b.run(run_id).status == "queued"

    async def deletion_first(sessions: Sessions, target: dict[str, Any]) -> None:
        real, started = agent_api.holding, []

        async def start() -> str:
            async with sessions() as db, db.begin():
                return await b.creating(db, target)

        async def last_look(db: AsyncSession, tenant_id: str, agent_id: str) -> Any:
            found = await real(db, tenant_id, agent_id)
            looks.append(found)
            if len(looks) == 2:
                started.append(asyncio.create_task(start()))
                assert await b.blocked(started[0])
            return found

        looks: list[Any] = []
        with monkeypatch.context() as patch:
            patch.setattr(agent_api, "holding", last_look)
            assert (await delete(b, sessions, target["id"]))["data"] is True
        with pytest.raises(Refused) as caught:
            await started[0]
        assert caught.value.status == 404 and not exists(b, target["id"])

    for _ in range(LAPS):
        target = b.canvas(small())
        b.hosted(lambda sessions, target=target: (run_first if first == "run" else deletion_first)(sessions, target))
    with b.engine.connect() as reader:
        orphans = sa.select(sa.func.count()).select_from(Run).where(Run.terminal_at.is_(None), ~sa.exists().where(UserCanvas.id == Run.target["id"].astext))
        assert reader.scalar(orphans) == 0


MANY = sa.text("""
    INSERT INTO usr_ai.t_ai_runs
    SELECT (jsonb_populate_record(r, jsonb_build_object(
        'id', md5('run' || n), 'created_at', r.created_at + n * interval '1 second', 'target', jsonb_set(r.target, '{id}', to_jsonb(md5('agent' || n % 200)))
    ))).* FROM usr_ai.t_ai_runs r, generate_series(1, 4000) n WHERE r.id = :run
""")


def test_the_questions_about_an_agent_use_its_index(b: Bench) -> None:
    """One person has thousands of Runs with two hundred Agents. In a small table every plan costs the same."""
    run = b.start(b.canvas(small()))
    assert b.cancel(run) == "cancelled"
    with b.engine.connect() as db:
        db.execute(MANY, {"run": run})
        db.exec_driver_sql("ANALYZE usr_ai.t_ai_runs")
        agent, actor = db.execute(sa.select(Run.target["id"].astext, Run.actor_ref).where(Run.id == sa.func.md5("run7"))).one()
        everything = sa.select(Run.id).where(Run.target["id"].astext == agent, Run.tenant_id == b.owner)
        history = everything.where(Run.actor_ref == actor).order_by(Run.created_at.desc(), Run.id.desc()).limit(21)
        unfinished = everything.where(Run.terminal_at.is_(None))
        plans = ["\n".join(db.scalars(sa.text("EXPLAIN " + str(query.compile(db, compile_kwargs={"literal_binds": True}))))) for query in (everything, history, unfinished)]
        db.rollback()
    assert "ix_run_agent" in plans[0] and "ix_run_agent" in plans[1], plans
    # Unfinished Runs have an index of their own as well, and either will do.
    assert "Seq Scan" not in plans[2], plans
