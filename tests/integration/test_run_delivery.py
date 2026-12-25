"""Committed notifications reach Valkey at least once. Uncommitted ones never do."""

from __future__ import annotations

import asyncio
import random
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from datetime import timedelta
from functools import partial
from typing import Any

import pytest
import sqlalchemy as sa
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.run_models import RunEvent, RunOutbox
from api.run_platform import apply_run_event, dispatcher
from api.run_platform.commands import Refused
from api.run_platform.dispatcher import backlog, claim, dispatch, settle
from api.run_platform.endings import finish
from api.run_platform.lease import candidates, give_back, take
from api.run_platform.progress import Sessions, advance
from api.run_platform.reading import events
from api.run_platform.stream import client, publish, streams
from common.app_config import RedisConfig
from common.config_utils import CONFIGS
from tests.integration.conftest import _ensure_service
from tests.support import services
from tests.support.run_bench import ANSWER, FILLED, Bench, bench, small
from tests.support.run_processes import Valkey
from tests.support.run_progress_host import refused

pytestmark = pytest.mark.integration

Sent = dict[str, list[tuple[str, int, str]]]


@pytest.fixture(scope="module")
def shared(tmp_path_factory: pytest.TempPathFactory, postgres_service: None) -> Iterator[Bench]:
    with bench(tmp_path_factory.mktemp("delivery")) as value:
        yield value


@pytest.fixture
def lab(shared: Bench) -> Iterator[Bench]:
    """Nothing is due but what the test itself writes."""
    shared.update(RunOutbox, RunOutbox.published_at.is_(None), published_at=sa.func.clock_timestamp())
    yield shared


@pytest.fixture
def valkey(shared: Bench, service_manager: services.ServiceManager) -> Iterator[Valkey]:
    _ensure_service(service_manager, "redis")
    value = Valkey(dict(CONFIGS["redis"]))
    yield value
    value.close()
    with value.direct() as direct:
        direct.delete(*streams(shared.generation).values())


def sent(b: Bench, valkey: Valkey) -> Sent:
    with valkey.direct() as direct:
        return {topic: [(fields["run_id"], int(fields["seq"]), fields["event_id"]) for _, fields in direct.xrange(name)] for topic, name in streams(b.generation).items()}


def due(b: Bench) -> int:
    with b.engine.connect() as reader:
        return int(reader.scalar(sa.select(sa.func.count()).select_from(RunOutbox).where(RunOutbox.published_at.is_(None))) or 0)


def now(b: Bench) -> None:
    """The next attempt is due. Only the stored time moves, never a clock."""
    b.update(RunOutbox, RunOutbox.published_at.is_(None), next_at=sa.func.clock_timestamp())


def with_client(b: Bench, valkey: Valkey, call: Callable[[Sessions, Redis], Awaitable[Any]]) -> Any:
    async def invoke(sessions: Sessions) -> Any:
        async with client(RedisConfig(**valkey.through)) as redis:
            return await call(sessions, redis)

    return b.hosted(invoke)


def once(b: Bench, valkey: Valkey) -> tuple[int, bool]:
    result: tuple[int, bool] = with_client(b, valkey, lambda sessions, redis: dispatch(sessions, redis, b.generation))
    return result


def test_only_committed_events_are_sent_and_each_once(lab: Bench, valkey: Valkey) -> None:
    target = lab.canvas(small())
    with refused(lab.engine, "t_ai_run_outbox"), pytest.raises(sa.exc.DBAPIError, match="controlled rollback"):
        lab.start(target)
    assert once(lab, valkey) == (0, True) and sent(lab, valkey) == {"ready": [], "event": []}
    run_id = lab.start(target)
    # Accepted and queued, and the second one wakes a worker.
    assert once(lab, valkey) == (3, True) and once(lab, valkey) == (0, True)
    result = sent(lab, valkey)
    assert [(run, seq) for run, seq, _ in result["ready"]] == [(run_id, 2)]
    assert sorted((run, seq) for run, seq, _ in result["event"]) == [(run_id, 1), (run_id, 2)]
    with valkey.direct() as direct:
        fields = {key for name in streams(lab.generation).values() for _, entry in direct.xrange(name) for key in entry}
    # No text, no state and no person.
    assert fields == {"event_id", "run_id", "seq"}


def test_two_dispatchers_share_the_work(lab: Bench, valkey: Valkey, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dispatcher, "claim", partial(claim, limit=7))
    target = lab.canvas(small())
    runs = [lab.start(target) for _ in range(20)]

    async def compete(sessions: Sessions, redis: Redis) -> list[int]:
        async def work() -> int:
            total = 0
            while size := (await dispatch(sessions, redis, lab.generation))[0]:
                total += size
            return total

        return list(await asyncio.gather(*(work() for _ in range(4))))

    shares = with_client(lab, valkey, compete)
    assert sum(shares) == 60 and sum(share > 0 for share in shares) > 1 and due(lab) == 0
    assert Counter((run, seq) for run, seq, _ in sent(lab, valkey)["event"]) == Counter((run, seq) for run in runs for seq in (1, 2))


def test_a_claim_hides_a_batch_only_for_a_while(lab: Bench, valkey: Valkey) -> None:
    lab.start(lab.canvas(small()))
    first = lab.host(lambda db: claim(db, lab.generation))
    assert len(first) == 3 and once(lab, valkey) == (0, True)
    with lab.engine.connect() as reader:
        wait = reader.execute(sa.select(RunOutbox.next_at - sa.func.clock_timestamp()).where(RunOutbox.published_at.is_(None))).scalars().all()
    assert all(timedelta(seconds=20) < one <= timedelta(seconds=30) for one in wait)
    # The dispatcher crashed after it had sent everything, but before it could say so.
    with_client(lab, valkey, lambda sessions, redis: publish(redis, lab.generation, [notice.message for notice in first]))
    now(lab)
    assert once(lab, valkey) == (3, True) and due(lab) == 0
    twice = sent(lab, valkey)["event"]
    # The same event twice, never a second number for it.
    assert len(twice) == 4 and len({*twice}) == 2


def test_a_repeated_hint_starts_nothing_twice(lab: Bench, valkey: Valkey) -> None:
    run_id = lab.start(lab.canvas(small()))
    candidate = lab.candidate(run_id)
    held = lab.take(run_id)
    now(lab)
    once(lab, valkey)
    with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
        lab.host(lambda db: take(db, lab.access, lab.generation, candidate, owner="woken again"))
    assert lab.proof(run_id)["events"].count("run.started") == 1
    lab.host(lambda db: give_back(db, lab.generation, held))


@pytest.mark.parametrize("mode", ["refuse", "silent"])
def test_failures_are_repeated_later_and_later(lab: Bench, valkey: Valkey, mode: Any) -> None:
    lab.start(lab.canvas(small()))
    valkey.switch(mode)
    delays = []
    for age in (0, 4, 300):
        lab.update(RunEvent, RunEvent.id.in_(sa.select(RunOutbox.event_id).where(RunOutbox.published_at.is_(None))), created_at=sa.func.clock_timestamp() - timedelta(seconds=age))
        now(lab)
        started = time.monotonic()
        assert once(lab, valkey) == (3, False)
        # Neither the caller nor PostgreSQL waits for a server that does not answer.
        assert time.monotonic() - started < 5
        with lab.engine.connect() as reader:
            delays.append(max(reader.execute(sa.select(RunOutbox.next_at - sa.func.clock_timestamp()).where(RunOutbox.published_at.is_(None))).scalars()).total_seconds())
    assert delays[0] <= 5 and 3 < delays[1] <= 9 and 50 < delays[2] <= 60
    assert lab.host(lambda db: backlog(db, lab.generation)) > timedelta(minutes=4)
    valkey.switch("forward")
    now(lab)
    assert once(lab, valkey) == (3, True) and lab.host(lambda db: backlog(db, lab.generation)) == timedelta()


def test_another_generation_sends_and_settles_nothing(lab: Bench, valkey: Valkey) -> None:
    lab.start(lab.canvas(small()))
    notices = lab.host(lambda db: claim(db, lab.generation))
    for call in (lambda db: claim(db, "restored"), lambda db: settle(db, "restored", notices, sent=True), lambda db: backlog(db, "restored")):
        with pytest.raises(Refused, match="RUN_CONTROL_PLANE_UNAVAILABLE"):
            lab.host(call)
    assert due(lab) == 3


def test_readers_miss_nothing_while_a_run_is_written(lab: Bench) -> None:
    """Readers ask PostgreSQL by number. Each is slow at other places and reads pages of other sizes."""
    dice = random.Random(5)
    run_id = lab.start(lab.canvas(small()))
    done = asyncio.Event()

    async def follow(sessions: Sessions, seen: list[Any]) -> None:
        while not (done.is_set() and seen and seen[-1].type == "run.completed"):
            async with sessions() as db, db.begin():
                seen += (await events(db, lab.access, lab.generation, run_id, after=seen[-1].seq if seen else 0, limit=dice.choice([1, 2, 50]))).events
            await asyncio.sleep(dice.choice([0, 0.01, 0.2]))

    async def write(sessions: Sessions) -> None:
        async def one(call: Callable[[AsyncSession], Awaitable[Any]]) -> Any:
            async with sessions() as db, db.begin():
                return await call(db)

        for outcome in ("waiting_input", "finished"):
            found = {one.run_id: one for one in await one(lambda db: candidates(db, lab.generation, limit=1000))}[run_id]
            held = await one(lambda db, found=found: take(db, lab.access, lab.generation, found, owner="writer"))
            assert await advance(sessions, lab.access, lab.generation, held) == outcome
            await asyncio.sleep(0.3)
            await one((lambda db: lab.answering(db, run_id, FILLED)) if outcome == "waiting_input" else (lambda db, held=held: finish(db, lab.access, lab.generation, held)))
        done.set()

    async def together(sessions: Sessions) -> None:
        async with asyncio.timeout(60):
            await asyncio.gather(write(sessions), *(follow(sessions, seen) for seen in readers))

    readers: list[list[Any]] = [[] for _ in range(4)]
    lab.hosted(together)
    whole = lab.host(lambda db: events(db, lab.access, lab.generation, run_id, after=0, limit=200)).events
    assert [event.seq for event in whole] == [*range(1, 9)] and whole[-2].data["parts"][0]["text"] == ANSWER
    projection = None
    for event in whole:
        projection = apply_run_event(projection, event)
    assert projection is not None and projection.last_event_seq == 8
    assert all(seen == whole for seen in readers)
