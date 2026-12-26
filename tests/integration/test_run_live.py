"""Following a Run over a real connection: it may break anywhere, and nothing is lost, repeated or kept."""

from __future__ import annotations

import asyncio
import json
import socket
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest

from api.db.db_models import User, UserCanvas
from api.db.run_models import RunEvent
from api.run_platform.commands import ROOT
from api.run_platform.dispatcher import serve as deliver
from api.run_platform.endings import finish
from api.run_platform.execution import Sessions
from api.run_platform.lease import Held, candidates, take
from api.run_platform.live import Tempo
from api.run_platform.maintenance import set_gate
from api.run_platform.progress import advance
from api.run_platform.stream import client, streams
from common.app_config import RedisConfig
from common.config_utils import CONFIGS
from tests.integration.conftest import _ensure_service
from tests.support import services
from tests.support.run_bench import FILLED, Bench, bench, small
from tests.support.run_pilot import Following, Page, pilot, serving, signed_in
from tests.support.run_processes import Valkey

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def shared(tmp_path_factory: pytest.TempPathFactory, postgres_service: None) -> Iterator[Bench]:
    with bench(tmp_path_factory.mktemp("live")) as value:
        value.host(lambda db: set_gate(db, value.generation, "open"))
        yield value


@pytest.fixture(scope="module")
def ended(shared: Bench) -> str:
    held = shared.through(shared.canvas(small()))
    shared.host(lambda db: finish(db, shared.access, shared.generation, held))
    return held.run_id


@pytest.fixture
def valkey(shared: Bench, service_manager: services.ServiceManager) -> Iterator[Valkey]:
    _ensure_service(service_manager, "redis")
    value = Valkey(dict(CONFIGS["redis"]))
    yield value
    value.close()
    with value.direct() as direct:
        direct.delete(*streams(shared.generation).values())


Use = Callable[[Page, Sessions], Awaitable[Any]]


def online(b: Bench, monkeypatch: pytest.MonkeyPatch, use: Use, **changes: Any) -> Any:
    token = signed_in(b)

    async def work(sessions: Sessions) -> Any:
        async with serving(pilot(b, monkeypatch, sessions, **changes)) as (url, _, _), httpx.AsyncClient(base_url=url, timeout=30, limits=httpx.Limits(max_connections=None)) as http:
            async with asyncio.timeout(90):
                return await use(Page(http, token), sessions)

    return b.hosted(work)


def refusal(response: httpx.Response) -> tuple[int, str]:
    return response.status_code, json.loads(response.content)["error"]["code"]


async def steps(b: Bench, sessions: Sessions, run_id: str) -> AsyncIterator[int]:
    """Carry a small Run through, one commit after the other. Each time the number of its last event."""

    async def one(call: Callable[[Any], Awaitable[Any]]) -> Any:
        async with sessions() as db, db.begin():
            return await call(db)

    async def begin() -> Held:
        found = {each.run_id: each for each in await one(lambda db: candidates(db, b.generation, limit=1000))}[run_id]
        held: Held = await one(lambda db: take(db, b.access, b.generation, found, owner="writer"))
        return held

    held = await begin()
    yield 3
    assert await advance(sessions, b.access, b.generation, held) == "waiting_input"
    yield 4
    await one(lambda db: b.answering(db, run_id, FILLED))
    yield 5
    held = await begin()
    yield 6
    assert await advance(sessions, b.access, b.generation, held) == "finished"
    await one(lambda db: finish(db, b.access, b.generation, held))
    yield 8


def test_a_reader_may_leave_after_any_event_and_continue(shared: Bench, ended: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def use(page: Page, sessions: Sessions) -> None:
        whole = (await page.read(f"/{ended}/events"))["events"]
        assert [event["seq"] for event in whole] == [*range(1, 9)] and whole[-1]["type"] == "run.completed"
        for cut in range(9):
            seen = []
            async with page.follow(ended) as stream:
                assert stream.response.headers["content-type"].startswith("text/event-stream")
                assert stream.response.headers["cache-control"] == "no-store" and "access-control-allow-origin" not in stream.response.headers
                for _ in range(cut):
                    seen.append(await stream.next())
            for query, headers in ((f"?after={cut}", {}), ("", {"Last_Event_ID": str(cut)}), (f"?after={cut}", {"Last_Event_ID": str(cut)})):
                async with page.follow(ended, query, **headers) as stream:
                    # The server ends it itself, because nothing can follow.
                    assert seen + await stream.rest() == whole
        for query, headers, code in (
            ("?after=9", {}, "CURSOR_CONFLICT"),
            ("?after=2", {"Last_Event_ID": "3"}, "CURSOR_CONFLICT"),
            ("?after=-1", {}, "RUN_REQUEST_INVALID"),
            ("?after=1&after=1", {}, "RUN_REQUEST_INVALID"),
            ("?limit=1", {}, "RUN_REQUEST_INVALID"),
            ("", {"Last_Event_ID": "two"}, "RUN_REQUEST_INVALID"),
        ):
            async with page.follow(ended, query, **headers) as stream:
                await stream.response.aread()
                assert refusal(stream.response) == (400, code)
        async with page.follow("0" * 32) as stream:
            await stream.response.aread()
            assert refusal(stream.response) == (404, "RUN_NOT_FOUND")

    online(shared, monkeypatch, use)


@pytest.mark.parametrize("mode", ["told", "lost", "refuse", "silent"])
def test_every_event_arrives_in_time_even_without_a_notice(shared: Bench, valkey: Valkey, monkeypatch: pytest.MonkeyPatch, mode: Any) -> None:
    run_id = shared.start(shared.canvas(small()))
    if mode in {"refuse", "silent"}:
        valkey.switch(mode)

    async def use(page: Page, sessions: Sessions) -> dict[int, float]:
        committed: dict[int, float] = {}
        delay: dict[int, float] = {}

        async def follow() -> None:
            async with page.follow(run_id) as stream:
                while (event := await stream.next()) is not None:
                    seen[event["seq"]] = time.monotonic()

        async def write() -> None:
            before = 2
            async for last in steps(shared, sessions, run_id):
                committed.update(dict.fromkeys(range(before + 1, last + 1), time.monotonic()))
                before = last
                # The reader is quiet again, so that every event has to wake it.
                for _ in range(750):
                    if last in seen:
                        break
                    await asyncio.sleep(0.02)

        seen: dict[int, float] = {}
        leaving = asyncio.Event()
        async with client(RedisConfig(**valkey.through)) as redis:
            delivery = asyncio.create_task(deliver(sessions, redis, shared.generation, leaving)) if mode == "told" else None
            await asyncio.gather(follow(), write())
            leaving.set()
            if delivery:
                await delivery
        assert [*seen] == [*range(1, 9)]
        delay |= {seq: seen[seq] - moment for seq, moment in committed.items()}
        return delay

    # Without any notice a scan finds it. One case waits for the real one, the others do not have to.
    usual = mode in {"told", "lost"}
    delay = online(shared, monkeypatch, use, redis=valkey.through, tempo=None if usual else {"scan": 1.0})
    # A dispatcher looks every half second.
    assert max(delay.values()) < {"told": 2, "lost": 7}.get(mode, 3), delay


@pytest.mark.parametrize("loss", ["disabled", "signed out", "moved", "drained"])
def test_a_lost_permission_ends_the_stream(shared: Bench, monkeypatch: pytest.MonkeyPatch, loss: str) -> None:
    assert Tempo().check <= 30
    target = shared.canvas(small())
    run_id = shared.start(target)
    person, agent = User.id == shared.owner, UserCanvas.id == target["id"]
    changes: dict[str, tuple[Any, dict[str, Any], dict[str, Any]]] = {
        "disabled": (User, {"is_active": False}, {"is_active": True}),
        "signed out": (User, {"access_token": "gone"}, {}),
        "moved": (UserCanvas, {"user_id": "somebody else"}, {"user_id": shared.owner}),
    }

    async def use(page: Page, sessions: Sessions) -> None:
        async with page.follow(run_id) as stream:
            assert [(await stream.next() or {})["seq"] for _ in range(2)] == [1, 2]
            if loss == "drained":
                # Nothing new begins, and what is there stays readable.
                async with sessions() as db, db.begin():
                    await set_gate(db, shared.generation, "drain")
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(3):
                        await stream.next()
                return
            model, taken, _ = changes[loss]
            shared.update(model, person if model is User else agent, **taken)
            started = time.monotonic()
            assert await stream.next() is None
            assert time.monotonic() - started < 3
        async with page.follow(run_id, "?after=2") as again:
            await again.response.aread()
            assert again.response.status_code in {401, 404}

    try:
        online(shared, monkeypatch, use, tempo={"check": 1.0})
    finally:
        if loss == "drained":
            shared.host(lambda db: set_gate(db, shared.generation, "open"))
        elif restored := changes[loss][2]:
            shared.update(changes[loss][0], person if changes[loss][0] is User else agent, **restored)


@asynccontextmanager
async def deaf(page: Page, run_id: str) -> AsyncIterator[None]:
    """A client that asks and never reads."""
    url = page.client.base_url
    with socket.socket() as line:
        line.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        line.setblocking(False)
        loop = asyncio.get_running_loop()
        await loop.sock_connect(line, (url.host, url.port or 80))
        head = f"GET {ROOT}/{run_id}/stream HTTP/1.1\r\nHost: {url.host}:{url.port}\r\n" + "".join(f"{name}: {value}\r\n" for name, value in page.headers().items())
        await loop.sock_sendall(line, (head + "\r\n").encode())
        yield


def test_a_client_that_does_not_read_only_hurts_itself(shared: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    held = shared.through(shared.canvas(small()))
    shared.host(lambda db: finish(db, shared.access, shared.generation, held))
    # Far more than the buffers of both sides can hold.
    shared.update(RunEvent, RunEvent.run_id == held.run_id, RunEvent.kind == "message.snapshot", data={"parts": [{"type": "text", "text": "x" * 24_000_000}]})
    other = shared.start(shared.canvas(small()))
    pool: Any = shared._pool.pool

    async def use(page: Page, sessions: Sessions) -> None:
        async with deaf(page, held.run_id), page.follow(other) as stream:
            assert [(await stream.next() or {})["seq"] for _ in range(2)] == [1, 2]
            async for last in steps(shared, sessions, other):
                async with asyncio.timeout(3):
                    while ((await stream.next()) or {})["seq"] != last:
                        pass
            # It is out after its patience, so it no longer counts.
            async with asyncio.timeout(10):
                while True:
                    async with page.follow(other, "?after=8") as again:
                        if again.response.status_code == 200:
                            break
                    await asyncio.sleep(0.2)
        used = []
        for _ in range(100):
            used.append(pool.checkedout())
            await asyncio.sleep(0.01)
        # Only the scan for the stream that is left.
        assert max(used) <= 1 and used.count(0) > 60, used

    online(shared, monkeypatch, use, tempo={"patience": 1.0, "scan": 0.2, "each": 2})


def test_quiet_streams_hold_no_connection_and_are_counted(shared: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    run_id = shared.start(shared.canvas(small()))
    pool: Any = shared._pool.pool

    async def use(page: Page, sessions: Sessions) -> None:
        async def quiet(leave: asyncio.Event, ready: asyncio.Semaphore) -> int:
            async with page.follow(run_id, "?after=2") as stream:
                if stream.response.status_code != 200:
                    await stream.response.aread()
                    assert refusal(stream.response) == (429, "RUN_CAPACITY_EXCEEDED")
                    ready.release()
                    return 0
                ready.release()
                reading = asyncio.create_task(stream.next())
                await leave.wait()
                assert not reading.done() and stream.comments > 1
                reading.cancel()
                return 1

        leave, ready = asyncio.Event(), asyncio.Semaphore(0)
        crowd = [asyncio.create_task(quiet(leave, ready)) for _ in range(45)]
        for _ in crowd:
            await ready.acquire()
        await asyncio.sleep(0.5)
        used = []
        for _ in range(200):
            used.append(pool.checkedout())
            await asyncio.sleep(0.01)
        # Only the one short scan for everybody.
        assert max(used) <= 1 and used.count(0) > 150, used
        leave.set()
        assert sum(await asyncio.gather(*crowd)) == 40
        # Whoever leaves makes room at once.
        async with asyncio.timeout(5):
            while True:
                async with page.follow(run_id, "?after=2") as stream:
                    if stream.response.status_code == 200:
                        return
                await asyncio.sleep(0.05)

    online(shared, monkeypatch, use, tempo={"each": 40, "beat": 0.5, "scan": 0.5})


def test_a_stream_ends_with_its_time_and_with_its_server(shared: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    run_id = shared.start(shared.canvas(small()))
    token = signed_in(shared)

    async def work(sessions: Sessions) -> None:
        app = pilot(shared, monkeypatch, sessions, tempo={"life": 2.0})
        async with serving(app) as (url, _, _), httpx.AsyncClient(base_url=url, timeout=30) as http, Page(http, token).follow(run_id) as stream:
            started = time.monotonic()
            assert [event["seq"] for event in await stream.rest()] == [1, 2] and 1.5 < time.monotonic() - started < 3
        app = pilot(shared, monkeypatch, sessions, tempo={"life": 600.0})
        async with serving(app) as (url, server, task), httpx.AsyncClient(base_url=url, timeout=30) as http:
            page = Page(http, token)

            async def follow(stream: Following) -> list[int]:
                return [event["seq"] for event in await stream.rest()]

            async with page.follow(run_id) as one, page.follow(run_id, "?after=1") as two:
                readers = [asyncio.create_task(follow(one)), asyncio.create_task(follow(two))]
                await asyncio.sleep(0.5)
                started = time.monotonic()
                # What the signal handler of uvicorn does. It then waits for every open answer.
                server.should_exit = True
                assert await asyncio.gather(*readers) == [[1, 2], [2]]
                await asyncio.wait_for(asyncio.shield(task), 5)
                assert time.monotonic() - started < 4

    shared.hosted(work)
