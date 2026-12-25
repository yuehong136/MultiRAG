"""Two API servers, two workers, two dispatchers and two settlers under load, while every kind of process fails."""

from __future__ import annotations

import asyncio
import random
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.db.run_models import Run, RunCommand, RunLease, RunNodeResult, RunOutbox, RunPermit, RunSend, RunToolCall
from api.db.services.canvas_run_access import background_access
from api.run_platform.commands import Refused
from api.run_platform.ledger import read_events
from api.run_platform.stream import streams
from common.config_utils import CONFIGS
from tests.integration.conftest import _ensure_service
from tests.support import services
from tests.support.run_admission import SECRET_TEXT, Lab, cancel_binding, pair
from tests.support.run_approvals import RECORDS, Desk
from tests.support.run_bench import BANK, FILLED, Place, banking, proof, serve, working
from tests.support.run_outside import Outside, outside, question
from tests.support.run_processes import FAST, SAID, Crew, Faults, Member, Valkey, full, until
from tests.support.run_wire import Wire, wire

pytestmark = pytest.mark.integration

_ENDS = {"completed", "failed", "interrupted", "cancelled"}


@pytest.fixture
def valkey(service_manager: services.ServiceManager) -> Iterator[Valkey]:
    _ensure_service(service_manager, "redis")
    value = Valkey(dict(CONFIGS["redis"]))
    yield value
    value.close()


@pytest.fixture
def epoch(valkey: Valkey) -> Iterator[str]:
    """A generation of its own, because the streams of every test are on one server."""
    value = "mixed-" + uuid4().hex[:10]
    yield value
    with valkey.direct() as direct:
        direct.delete(*streams(value).values())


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
            engine = Place(self.lab.engine.url.render_as_string(hide_password=False), self.lab.generation, "reader").engine()
            sessions = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
            access = background_access({"source": "web_session", "user_id": self.lab.owner})
            try:
                last = False
                while not last:
                    last = self.done.is_set()
                    for run_id in list(self.people.runs):
                        seen = self.seen.setdefault(run_id, [])
                        while page := await self._page(sessions, access, self.lab.generation, run_id, seen[-1].seq if seen else 0):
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
    async def _page(sessions: Any, access: Any, generation: str, run_id: str, after: int) -> list[Any]:
        try:
            async with sessions() as db, db.begin():
                return list(await read_events(db, access, generation, run_id, after=after, limit=random.choice([1, 3, 200])))
        except Refused as refusal:
            assert refusal.status == 503
            return []


def storm(lab: Lab, crew: Crew, people: People, reader: Reader, valkey: Valkey, faults: Faults) -> None:
    """Six clients at work while every kind of process is killed or frozen. Returns when everything has been told."""
    dice = random.Random(20261224)
    workers: list[Member] = [crew.worker(faults, **FAST) for _ in range(2)]
    senders = [crew.dispatcher() for _ in range(2)]
    # At the pace of an operator, because the time that a cancellation takes is a promise.
    settlers = [crew.settler() for _ in range(2)]
    for member in (*workers, *senders, *settlers):
        member.started()

    def renew(members: list[Member], start: Callable[[], Member]) -> None:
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
        *[lambda: renew(workers, lambda: crew.worker(faults, **FAST))] * 4,
        *[lambda: freeze(workers)] * 3,
        *[lambda: renew(senders, crew.dispatcher)] * 2,
        lambda: freeze(senders),
        *[lambda: renew(settlers, crew.settler)] * 2,
        *[lambda: freeze(settlers)] * 2,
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


def test_mixed_load_survives_every_kind_of_failure(tmp_path: Path, valkey: Valkey, epoch: str, postgres_service: None) -> None:
    folder = tmp_path / "crew"
    folder.mkdir()
    with pair(tmp_path, generation=epoch) as lab:
        lab.canvas(full())
        crew = Crew(lab.engine.url, epoch, folder, valkey.through)
        people = People(lab)
        reader = Reader(lab, people)
        try:
            storm(lab, crew, people, reader, valkey, Faults(slow=0.6))
            check(lab, people, reader, valkey)
        finally:
            people.enough.set()
            reader.done.set()
            crew.close(SECRET_TEXT, "synthetic-name", SAID)


@dataclass(frozen=True)
class Order:
    """What one Run was asked to do, and what a person would say to it."""

    key: str
    tool: str
    agreed: bool = True
    cancelled: Literal["", "soon", "sent"] = ""


class Buyers(People):
    """Clients whose Runs pay, settle and note things at a bank that they reach through a bad line."""

    def __init__(self, lab: Lab, line: Wire) -> None:
        super().__init__(lab)
        self.line = line
        self.orders: dict[str, Order] = {}
        self._shared: Counter[str] = Counter()
        self._mutex = threading.Lock()

    def _contested(self, tool: str) -> str:
        """Every number is given out twice, so two clients want the same action at about the same time."""
        with self._mutex:
            self._shared[tool] += 1
            return f"C-{tool}-{(self._shared[tool] - 1) // 2}"

    def _next(self, number: int, lap: int, dice: random.Random) -> tuple[Order, list[Any]]:
        fresh = f"{dice.choice(['A', 'A', 'late', 'slow', 'refused'])}-{number}-{lap}"
        if lap == 0:
            # Nothing of this may depend on luck.
            return [
                (Order(self._contested("pay"), "pay"), []),
                (Order(self._contested("pay"), "pay"), []),
                (Order(f"lost-{number}", "pay"), ["lost"]),
                (Order(f"twice-{number}", "settle"), ["unanswered", "dropped"]),
                (Order("", "note"), []),
                (Order(f"never-{number}", "pay", agreed=False), []),
            ][number]
        if lap == 1 and number < 5:
            # The action has left when its Run is cancelled. The first three can still be found out in time.
            return [
                (Order("A-cut", "pay", cancelled="sent"), ["dropped"]),
                (Order("slow-cut", "pay", cancelled="sent"), ["dropped"]),
                (Order("late-cut", "settle", cancelled="sent"), ["unanswered"]),
                (Order("hidden-cut", "settle", cancelled="sent"), ["dropped"]),
                (Order("lost-cut", "pay", cancelled="sent"), ["lost"]),
            ][number]
        tool = dice.choice(["pay", "pay", "settle", "note"])
        key = "" if tool == "note" else self._contested(tool) if dice.random() < 0.4 else fresh
        faults = [dice.choice(["lost", "dropped", "unanswered", "503"])] if key and dice.random() < 0.3 else []
        return Order(key, tool, agreed=dice.random() < 0.85, cancelled=dice.choice(["soon", "sent"]) if dice.random() < 0.2 else ""), faults

    def _decide(self, ref: str, state: Any) -> bool:
        return self.lab.host(lambda db: Desk().decide(db, self.lab.generation, ref, self.lab.owner, state))

    def _cancel(self, run_id: str) -> None:
        self.asked.add(run_id)
        self.command(cancel_binding(run_id), {"reason_code": "user_requested"}, run_id)

    def _cancel_once_sent(self, run_id: str) -> None:
        permits = RunPermit.command_id.in_(sa.select(RunCommand.id).where(RunCommand.run_id == run_id))
        until(lambda: _count(self.lab, RunPermit, permits) + _count(self.lab, Run, Run.id == run_id, Run.terminal_at.is_not(None)) > 0, 90, "Neither sent nor ended")
        self._cancel(run_id)

    def work(self, number: int) -> None:
        dice, lap = random.Random(number), 0
        while not self.enough.is_set():
            order, faults = self._next(number, lap, dice)
            lap += 1
            self.line.fail(order.key or "note", *faults)
            action = (order.tool, {"text": "x"} if order.tool == "note" else {"order": order.key, "amount": 5})
            binding = self.lab.message()
            run_id = self.command(binding, self.lab.create_body(binding, question([("look", {"n": lap})], [action, ("look", {"n": 0})])))["id"]
            self.orders[run_id] = order
            self.runs.append(run_id)
            wait = self.wait(run_id, {"waiting_input"})["interaction"]
            key = {"interaction_id": wait["interaction_id"], "revision": wait["revision"]}
            self.command({"operation": "interaction", "run_id": run_id, **key}, key | {"response": FILLED}, run_id)
            if order.cancelled == "soon":
                time.sleep(dice.uniform(0, 4))
                self._cancel(run_id)
            with ThreadPoolExecutor(1) as aside:
                cancelling = aside.submit(self._cancel_once_sent, run_id) if order.cancelled == "sent" else None
                while (run := self.wait(run_id, _ENDS | {"waiting_input"}))["status"] == "waiting_input":
                    for ref in run["interaction"]["approvals"]:
                        # A person who clicks twice, or too late, changes nothing.
                        self._decide(ref, "confirmed" if order.agreed else "cancelled")
                        assert not self._decide(ref, "confirmed")
                if cancelling is not None:
                    cancelling.result()


def test_actions_are_carried_out_at_most_once_under_the_same_failures(tmp_path: Path, valkey: Valkey, epoch: str, postgres_service: None) -> None:
    folder, tools = tmp_path / "crew", banking(approvals=Desk(), approval=True)
    folder.mkdir()
    with pair(tmp_path, tools, epoch) as lab, outside(tmp_path / "outside") as world, wire(world.servers["bank"]) as line:
        RECORDS.create(lab.engine)
        lab.canvas(working(BANK))
        crew = Crew(lab.engine.url, epoch, folder, valkey.through)
        crew.outside, crew.tools = replace(world, servers=world.servers | {"bank": line.url}), tools
        serve(lab.engine, lab.owner, crew.outside.servers)
        people = Buyers(lab, line)
        reader = Reader(lab, people)
        try:
            storm(lab, crew, people, reader, valkey, Faults(slow=0.2, reconcile=3, observe=5))
            told(lab, people, reader, valkey)
            audit(lab, people, world)
        finally:
            people.enough.set()
            reader.done.set()
            crew.close("synthetic-name", *(order.key for order in people.orders.values() if order.key))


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
    told(lab, people, reader, valkey)


def told(lab: Lab, people: People, reader: Reader, valkey: Valkey) -> None:
    """Both ways to follow a Run have reported every event, without a gap, and no cancellation took too long."""
    results = {run_id: proof(lab.engine, run_id) for run_id in people.runs}
    with lab.engine.connect() as db:
        ends = db.execute(sa.select(Run.terminal_at, Run.cancel_at, Run.cancel_cutoff).where(Run.cancel_at.is_not(None))).all()
    assert all(run.terminal_at and run.cancel_cutoff - run.cancel_at == timedelta(seconds=30) for run in ends)
    took = sorted((run.terminal_at - run.cancel_at).total_seconds() for run in ends)
    print("cancelled", len(took), "longest", [round(seconds, 1) for seconds in took[-3:]])
    assert took and took[-1] <= 40
    for run_id, result in results.items():
        seen = reader.seen[run_id]
        assert [event.seq for event in seen] == [*range(1, len(result["events"]) + 1)] and [event.type for event in seen] == result["events"]
    with valkey.direct() as direct:
        heard = {(fields["run_id"], int(fields["seq"])) for _, fields in direct.xrange(streams(lab.generation)["event"])}
    assert heard == {(run_id, seq) for run_id, result in results.items() for seq in range(1, len(result["events"]) + 1)}


def audit(lab: Lab, people: Buyers, world: Outside) -> None:
    """Compare what the ledger says about every action with what the bank and the line have written down."""
    results = {run_id: proof(lab.engine, run_id) for run_id in people.runs}
    with lab.engine.connect() as db:
        commands = {row.id: row for row in db.execute(sa.select(RunCommand.__table__))}
        permits = {row.command_id: row for row in db.execute(sa.select(RunPermit.__table__))}
        attempts = Counter(db.scalars(sa.select(RunPermit.command_id).join(RunSend, RunSend.permit_id == RunPermit.id)))
        records = {row.confirmation_id: row.state for row in db.execute(sa.select(RECORDS))}
        # Whoever is not cancelled at once has to be settled.
        settled = Counter(db.scalars(sa.select(Run.status).where(Run.terminal_at > Run.cancel_at)))
        calls = db.execute(sa.select(RunToolCall.run_id, RunToolCall.command_id, RunToolCall.role).where(RunToolCall.command_id.is_not(None))).all()
    effects, received = (Counter(record["key"] for record in world.records(file) if record.get("key")) for file in ("effects", "received"))
    # One document is carried out once, whoever asked for it and however often.
    assert effects and max(effects.values()) == 1, effects.most_common(3)
    by_key: dict[str, list[Any]] = {}
    for command in commands.values():
        order = people.orders[command.run_id]
        by_key.setdefault(order.key or command.id, []).append(command)
        limit = 3 if order.tool == "settle" else 1
        assert attempts[command.id] <= limit and (command.id in permits) == (attempts[command.id] > 0)
        assert command.state != "withdrawn" or command.id not in permits
    for key, same in by_key.items():
        allowed = sum(attempts[command.id] for command in same)
        states = Counter(command.state for command in same)
        assert received[key] <= people.line.sent(key) <= allowed, (key, states)
        assert effects[key] == 1 if states["applied"] else effects[key] <= states["open"] + states["unknown"], (key, states)
    assert not set(effects) - set(by_key)
    # A permit for a payment has used up one approval, and nothing else has.
    paid = [permit.approval_ref for command_id, permit in permits.items() if commands[command_id].operation == "pay"]
    assert None not in paid and len(set(paid)) == len(paid) and set(paid) == {ref for ref, state in records.items() if state == "consumed"}
    acted = {command.run_id for command in commands.values() if command.id in permits}
    unsettled = {command.run_id for command in commands.values() if command.id in permits and command.state in ("open", "unknown", "conflict")}
    for run_id, result in results.items():
        if (result["status"], result["code"]) == ("interrupted", "outcome_unknown"):
            # What came to light afterwards has changed the action, and not this end.
            assert run_id in acted, result
            continue
        assert run_id not in unsettled, result
        if result["status"] == "completed":
            assert result["answer"] == "answer: done"
        else:
            assert result["status"] == "cancelled" and run_id in people.asked, result
    assert settled["cancelled"] and settled["interrupted"], settled
    watched = sum(call.role == "observer" for call in calls)
    assert all(call.run_id == commands[call.command_id].run_id for call in calls if call.role == "issuer")
    takeovers = sum(result["fence"] > 6 for result in results.values())
    ends = Counter((result["status"], result["code"]) for result in results.values())
    print(
        "ends",
        dict(ends),
        "settled",
        dict(settled),
        "actions",
        dict(Counter(command.state for command in commands.values())),
        "watched",
        watched,
        "sent again",
        sum(count > 1 for count in attempts.values()),
        "taken over",
        takeovers,
    )
    assert takeovers >= 3 and watched and ends["completed", None] and ends["interrupted", "outcome_unknown"], "The failures hit nothing"
