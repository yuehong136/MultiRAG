"""Two API servers, two workers and two dispatchers under load, while every kind of process fails."""

from __future__ import annotations

import asyncio
import random
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.db.run_models import RunLease, RunNodeResult, RunOutbox
from api.db.services.canvas_run_access import background_access
from api.run_platform.commands import Refused
from api.run_platform.ledger import read_events
from api.run_platform.stream import streams
from common.config_utils import CONFIGS
from tests.integration.conftest import _ensure_service
from tests.support import services
from tests.support.run_admission import GENER, SECRET_TEXT, Lab, cancel_binding, pair
from tests.support.run_bench import FILLED, Place, proof
from tests.support.run_processes import FAST, SAID, Crew, Faults, Member, Valkey, full, until

pytestmark = pytest.mark.integration

_ENDS = {"completed", "failed", "interrupted", "cancelled"}


@pytest.fixture
def valkey(service_manager: services.ServiceManager) -> Iterator[Valkey]:
    _ensure_service(service_manager, "redis")
    value = Valkey(dict(CONFIGS["redis"]))
    yield value
    value.close()
    with value.direct() as direct:
        direct.delete(*streams(GENER).values())


class People:
    """Clients that only use HTTP, and repeat a command with its own key when an answer is lost."""

    def __init__(self, lab: Lab) -> None:
        self.lab = lab
        self.enough = threading.Event()
        self.runs: list[str] = []
        self.asked: set[str] = set()

    def sure(self, call: Callable[[Any], httpx.Response], *statuses: int) -> dict[str, Any]:
        deadline = time.monotonic() + 90
        while True:
            server = random.choice([self.lab.a, self.lab.b])
            try:
                response = call(server)
                if response.status_code in statuses:
                    return dict(response.json())
                assert response.status_code == 503, (response.status_code, response.json()["error"])
            except (httpx.HTTPError, RuntimeError) as error:  # it was killed, and its client is closed
                assert not isinstance(error, httpx.HTTPStatusError)
            assert time.monotonic() < deadline, "No server answers"
            time.sleep(0.1)

    def command(self, binding: dict[str, Any], body: dict[str, Any], run_id: str = "") -> dict[str, Any]:
        def reserve(server: Any) -> httpx.Response:
            ticket.append(server.ticket())
            response: httpx.Response = server.register(binding, ticket=ticket[-1])
            return response

        ticket: list[str] = []
        row = self.sure(reserve, 201)
        return dict(self.sure(lambda server: server.send(row, body=body, run_id=run_id), 200, 202)["run"])

    def wait(self, run_id: str, statuses: set[str]) -> dict[str, Any]:
        deadline = time.monotonic() + 90
        while True:
            run = dict(self.sure(lambda server: server.read(run_id), 200)["run"])
            if run["status"] in statuses:
                return run
            assert time.monotonic() < deadline, f"The Run stays {run['status']}"
            time.sleep(0.1)

    def work(self, number: int) -> None:
        dice = random.Random(number)
        while not self.enough.is_set():
            binding = self.lab.message()
            run_id = self.command(binding, self.lab.create_body(binding))["id"]
            self.runs.append(run_id)
            wait = self.wait(run_id, {"waiting_input"})["interaction"]
            key = {"interaction_id": wait["interaction_id"], "revision": wait["revision"]}
            self.command({"operation": "interaction", "run_id": run_id, **key}, key | {"response": FILLED}, run_id)
            if dice.random() < 0.25:
                time.sleep(dice.uniform(0, 3))
                self.asked.add(run_id)
                assert self.command(cancel_binding(run_id), {"reason_code": "user_requested"}, run_id)["status"] in _ENDS
            self.wait(run_id, _ENDS)


class Reader(threading.Thread):
    """Follows all Runs by number alone, and is slow at random."""

    def __init__(self, lab: Lab, people: People) -> None:
        super().__init__(daemon=True)
        self.lab, self.people = lab, people
        self.seen: dict[str, list[Any]] = {}
        self.done = threading.Event()
        self.error: BaseException | None = None

    def run(self) -> None:
        async def follow() -> None:
            engine = Place(self.lab.engine.url.render_as_string(hide_password=False), GENER, "reader").engine()
            sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
            access = background_access({"source": "web_session", "user_id": self.lab.owner})
            try:
                last = False
                while not last:
                    last = self.done.is_set()
                    for run_id in list(self.people.runs):
                        seen = self.seen.setdefault(run_id, [])
                        while page := await self._page(sessions, access, run_id, seen[-1].seq if seen else 0):
                            seen += page
                    await asyncio.sleep(random.uniform(0, 0.3))
            finally:
                await engine.dispose()

        try:
            with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None) as runner:
                runner.run(follow())
        except BaseException as error:
            self.error = error

    @staticmethod
    async def _page(sessions: Any, access: Any, run_id: str, after: int) -> list[Any]:
        try:
            async with sessions() as db, db.begin():
                return list(await read_events(db, access, GENER, run_id, after=after, limit=random.choice([1, 3, 200])))
        except Refused as refusal:
            assert refusal.status == 503
            return []


def test_mixed_load_survives_every_kind_of_failure(tmp_path: Path, valkey: Valkey, postgres_service: None) -> None:
    dice = random.Random(20261224)
    folder = tmp_path / "crew"
    folder.mkdir()
    with pair(tmp_path) as lab:
        lab.canvas(full())
        crew = Crew(lab.engine.url, GENER, folder, valkey.through)
        people = People(lab)
        reader = Reader(lab, people)
        try:
            slow = Faults(slow=0.6)
            workers: list[Member] = [crew.worker(slow, **FAST) for _ in range(2)]
            senders = [crew.dispatcher() for _ in range(2)]
            for member in (*workers, *senders):
                member.started()

            def replace(members: list[Member], start: Callable[[], Member]) -> None:
                index = dice.randrange(2)
                members[index].kill()
                members[index] = start()

            def freeze(members: list[Member]) -> None:
                # Longer than a lease, so somebody else has to take over.
                member = dice.choice(members)
                member.freeze()
                time.sleep(4.5)
                member.thaw()

            def silence() -> None:
                valkey.switch(dice.choice(["refuse", "silent"]))
                time.sleep(3)
                valkey.switch("forward")

            def restart() -> None:
                lab.b.stop(kill=True)
                lab.b.start()

            failures = [
                *[lambda: replace(workers, lambda: crew.worker(slow, **FAST))] * 4,
                *[lambda: freeze(workers)] * 3,
                *[lambda: replace(senders, crew.dispatcher)] * 2,
                lambda: freeze(senders),
                silence,
                restart,
            ]
            dice.shuffle(failures)
            reader.start()
            with ThreadPoolExecutor(6) as pool:
                clients = [pool.submit(people.work, number) for number in range(6)]
                try:
                    until(lambda: len(people.runs) >= 6, 30, "The clients started nothing")
                    for fail in failures:
                        fail()
                        time.sleep(dice.uniform(0.5, 2))
                finally:
                    people.enough.set()
                for client in clients:
                    client.result(timeout=150)
            until(lambda: _count(lab, RunOutbox, RunOutbox.published_at.is_(None)) == 0, 90, "Some notifications were never sent")
            reader.done.set()
            reader.join(30)
            assert reader.error is None and not reader.is_alive()
            check(lab, people, reader, valkey)
        finally:
            people.enough.set()
            reader.done.set()
            crew.close(SECRET_TEXT, "synthetic-name", SAID)


def _count(lab: Lab, model: Any, *where: Any) -> int:
    with lab.engine.connect() as db:
        return int(db.scalar(sa.select(sa.func.count()).select_from(model).where(*where)) or 0)


def check(lab: Lab, people: People, reader: Reader, valkey: Valkey) -> None:
    results = {run_id: proof(lab.engine, run_id) for run_id in people.runs}
    ends = Counter(result["status"] for result in results.values())
    takeovers = sum(result["fence"] > 4 for result in results.values())
    print("ends", dict(ends), "taken over", takeovers)
    assert takeovers >= 3, "The failures hit nothing"
    for run_id, result in results.items():
        if result["status"] == "completed":
            assert result["answer"] == SAID
        else:
            assert result["status"] == "cancelled" and run_id in people.asked and result["answer"] is None, result
    assert ends["completed"] and ends["cancelled"]
    assert _count(lab, RunLease, sa.or_(RunLease.owner.is_not(None), RunLease.until.is_not(None))) == 0
    # A node result only exists for the step that is being executed.
    with lab.engine.connect() as db:
        left = {row[0] for row in db.execute(sa.select(RunNodeResult.run_id).distinct())}
    assert all(results[run_id]["status"] == "cancelled" for run_id in left)
    for run_id, result in results.items():
        seen = reader.seen[run_id]
        assert [event.seq for event in seen] == [*range(1, len(result["events"]) + 1)] and [event.type for event in seen] == result["events"]
    with valkey.direct() as direct:
        heard = {(fields["run_id"], int(fields["seq"])) for _, fields in direct.xrange(streams(GENER)["event"])}
    assert heard == {(run_id, seq) for run_id, result in results.items() for seq in range(1, len(result["events"]) + 1)}
