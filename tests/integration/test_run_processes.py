"""Kill, freeze and cut off real worker and dispatcher processes. Every Run still ends once and correctly."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import psutil
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import User, UserCanvasVersion
from api.db.run_models import RunCommand, RunEvent, RunIssuer, RunLease, RunOutbox, RunTurn
from api.run_platform.execution import Sessions
from api.run_platform.lease import MAX_TAKEOVERS, Held
from api.run_platform.stream import streams
from common.config_utils import CONFIGS
from tests.integration.conftest import _ensure_service
from tests.support import services
from tests.support.agent_turns import Controlled, controlled_agent
from tests.support.run_bench import ANSWER, BANK, FILLED, PRIVATE, Bench, banking, bench, small, working
from tests.support.run_lab import pay_later
from tests.support.run_outside import Outside, outside, planned, question
from tests.support.run_processes import BAD, COUNT, FAST, GOOD, INVOKED, SAID, Crew, Faults, Member, Valkey, full
from tests.support.run_progress_host import saved
from tests.support.run_wire import Wire, wire

pytestmark = pytest.mark.integration


@pytest.fixture
def lab(tmp_path: Path, postgres_service: None) -> Iterator[Bench]:
    with bench(tmp_path) as value:
        yield value


@pytest.fixture
def valkey(lab: Bench, service_manager: services.ServiceManager) -> Iterator[Valkey]:
    _ensure_service(service_manager, "redis")
    value = Valkey(dict(CONFIGS["redis"]))
    yield value
    value.close()
    with value.direct() as client:
        client.delete(*streams(lab.generation).values())


@pytest.fixture
def crew(lab: Bench, valkey: Valkey, tmp_path: Path) -> Iterator[Crew]:
    folder = tmp_path / "crew"
    folder.mkdir()
    value = Crew(lab.engine.url, lab.generation, folder, valkey.through)
    yield value
    value.close(PRIVATE, "synthetic-name", lab.owner, SAID)


def answered(lab: Bench, target: dict[str, Any], count: int) -> list[str]:
    """Runs that wait for nothing but a worker."""
    runs = []
    for _ in range(count):
        held = lab.take(lab.start(target))
        assert lab.execute(held) == "waiting_input"
        lab.answer(held.run_id, FILLED)
        runs.append(held.run_id)
    return runs


def ended(lab: Bench, runs: list[str]) -> Callable[[], bool]:
    return lambda: all(lab.run(run_id).terminal_at is not None for run_id in runs)


def correct(lab: Bench, run_id: str, answer: str = SAID) -> dict[str, Any]:
    proof = lab.proof(run_id)
    assert (proof["status"], proof["answer"]) == ("completed", answer), proof
    # One start, and one more after the form. A takeover is not a new start.
    assert proof["events"].count("run.started") == 2
    return proof


def test_another_worker_continues_after_every_kill(lab: Bench, crew: Crew) -> None:
    """The real limits. One host dies at each place, and one other host inherits all Runs."""
    points = {"claimed": Faults("claimed"), "node": Faults("node:" + BAD), "before": Faults("before:4"), "after": Faults("after:5"), "ending": Faults("ending"), "ended": Faults("ended")}
    runs = answered(lab, lab.canvas(full()), len(points))
    victims = {name: crew.worker(faults, slots=1) for name, faults in points.items()}
    place = {name: crew.held(member) for name, member in victims.items()}
    assert sorted(place.values()) == sorted(runs)
    crew.until(lambda: GOOD in saved(lab.engine, place["node"])[1], 20, "The finished half of the batch was not saved")
    time.sleep(0.5)
    left = {name: (saved(lab.engine, run_id), crew.calls(run_id)) for name, run_id in place.items()}
    heir = crew.worker(slots=len(runs))
    heir.started()
    for member in victims.values():
        member.kill()
    seconds = crew.until(ended(lab, runs), 40, "A Run was not continued in time")
    print("continued after", round(seconds, 1))
    for name, run_id in place.items():
        proof = correct(lab, run_id)
        assert proof["takeovers"] == 0 or name in {"claimed", "ending"}, proof
        again = crew.calls(run_id) - INVOKED
        (_, results), _ = left[name]
        # Only what had begun without leaving a result ran again.
        assert again == (Counter([BAD]) if name == "node" else Counter()), (name, again)
        assert not again.keys() & results
    assert lab.proof(place["ended"])["fence"] == 4


def test_an_agent_keeps_its_turns_through_every_kill(lab: Bench, crew: Crew, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The model would ask for something else each time. What it asked for once stays."""
    points = ["asked:0", "kept:0", "called:0.0", "known:0.0", "asked:1", "kept:1", "called:1.0", "known:1.0", "asked:2", "kept:2"]
    # The form step runs in this process, and building the graph already loads the Agent.
    controlled_agent(monkeypatch, Controlled(planned))
    plan = question([("look", {"n": "$ask"}), ("find", {"n": "$ask"})], [("look", {"n": "$ask"})])
    with outside(tmp_path / "outside") as world:
        crew.outside = world
        target = lab.canvas(working())
        runs = [lab.ready(target, plan) for _ in points]
        victims = {point: crew.worker(Faults(point), slots=1) for point in points}
        place = {point: crew.held(member) for point, member in victims.items()}
        assert sorted(place.values()) == sorted(runs)
        time.sleep(0.5)
        before = {point: spoken(lab, run_id) for point, run_id in place.items()}
        asked = len(world.records("asked"))
        heir = crew.worker(slots=len(runs)).started()
        for member in victims.values():
            member.kill()
        crew.until(ended(lab, runs), 60, "An Agent was not continued in time")
        assert heir.process.is_alive()
        reads = Counter((record["tool"], record["n"]) for record in world.records("received"))
        repeated = 0
        for point, run_id in place.items():
            correct(lab, run_id, "answer: done")
            after = spoken(lab, run_id)
            assert before[point].items() <= after.items(), point
            called = [(call["name"], json.loads(call["arguments"])["n"]) for text in after.values() for call in json.loads(text).get("calls", [])]
            again = sum(reads[one] - 1 for one in called)
            # Only the read whose result was lost with the process.
            assert len(called) == 3 and again == point.startswith("called"), (point, again)
            repeated += again
        # Each kill in front of a commit costs one more question, and no other kill does.
        assert repeated == 2 and len(world.records("asked")) == 3 * len(points) + 3 and asked < 3 * len(points)
        # Whatever was read and thrown away belongs to no saved turn.
        assert sum(reads.values()) == 3 * len(points) + 2


@pytest.fixture
def bank(lab: Bench, crew: Crew, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Outside, Wire, dict[str, Any]]]:
    """A world whose bank every worker reaches through a wire of this process, and a graph that uses it."""
    controlled_agent(monkeypatch, Controlled(planned))
    with outside(tmp_path / "outside") as world, wire(world.servers["bank"]) as line:
        crew.outside = replace(world, servers=world.servers | {"bank": line.url})
        crew.tools = lab.tools = banking()
        yield world, line, lab.canvas(working(BANK))


def outcome(world: Outside, line: Wire, lab: Bench, run_id: str, order: str) -> tuple[Any, ...]:
    """The end of the Run, its permits, and what was sent, received and done for this order."""
    proof = lab.proof(run_id)
    received, effects = (sum(record.get("key") == order for record in world.records(file)) for file in ("received", "effects"))
    return proof["status"], proof["code"], len(lab.rows(run_id)["t_ai_run_permits"]), line.sent(order), received, effects


UNKNOWN = ("interrupted", "outcome_unknown")
DONE = ("completed", None)
# Every process ends at once, and new ones start. What happened outside before is on the right.
COLD: dict[str, tuple[Any, ...]] = {
    "asked:0": (*DONE, 1, 1, 1, 1),
    "kept:0": (*DONE, 1, 1, 1, 1),
    "permitted:0.0": (*UNKNOWN, 1, 0, 0, 0),
    "called:0.0": (*DONE, 1, 1, 1, 1),
    "known:0.0": (*DONE, 1, 1, 1, 1),
    "asked:1": (*DONE, 1, 1, 1, 1),
    "kept:1": (*DONE, 1, 1, 1, 1),
    "before:3": (*DONE, 1, 1, 1, 1),
}


def test_a_cold_start_never_repeats_an_action(lab: Bench, crew: Crew, bank: tuple[Outside, Wire, dict[str, Any]]) -> None:
    world, line, target = bank
    orders = {lab.ready(target, question([("pay", {"order": f"B-{at}", "amount": 1}), ("look", {"n": 1})])): f"B-{at}" for at in range(len(COLD))}
    victims = {point: crew.worker(Faults(point), slots=1) for point in COLD}
    place = {point: crew.held(member) for point, member in victims.items()}
    assert sorted(place.values()) == sorted(orders)
    for member in victims.values():
        member.kill()
    crew.worker(Faults(reconcile=5), slots=len(COLD), **FAST)
    crew.until(ended(lab, list(orders)), 100, "A Run with an action was not continued")
    found = {point: outcome(world, line, lab, run_id, orders[run_id]) for point, run_id in place.items()}
    assert found == COLD


@pytest.mark.parametrize(("point", "expected"), [("permitted:0.0", (*UNKNOWN, 1)), ("called:0.0", (*DONE, 1))])
def test_a_frozen_worker_cannot_act_twice(lab: Bench, crew: Crew, bank: tuple[Outside, Wire, dict[str, Any]], point: str, expected: tuple[Any, ...]) -> None:
    """It wakes up behind its permit or with an answer, and the Run has long been somebody else's."""
    world, line, target = bank
    order = "F-1"
    run_id = lab.ready(target, question([("pay", {"order": order, "amount": 1})]))
    heir = crew.spare(Faults(reconcile=2), slots=1, **FAST)
    frozen = crew.worker(Faults(point, stay=1), slots=1, **FAST)
    assert crew.held(frozen) == run_id
    frozen.freeze()
    heir.thaw()
    crew.until(ended(lab, [run_id]), 60, "The frozen worker blocks its Run")
    before = lab.rows(run_id)
    assert outcome(world, line, lab, run_id, order)[:3] == expected
    frozen.thaw()
    crew.until(lambda: "result=stopped" in frozen.text, 40, "The old executor did not notice")
    _, _, permits, sent, received, effects = outcome(world, line, lab, run_id, order)
    # Behind its permit it may still send this one request, and never a second one.
    assert permits == 1 and sent <= 1 and received == effects == sent
    after = lab.rows(run_id)
    # Its answer is evidence about the action. The Run, its events and its answer stay as they are.
    assert {name for name in after if after[name] != before[name]} <= {"t_ai_run_receipts", "sends", "t_ai_run_commands"}
    with lab.engine.connect() as reader:
        state = reader.scalars(sa.select(RunCommand.state).where(RunCommand.run_id == run_id)).one()
    assert state == "applied" if sent else state in ("unknown", "not_applied")
    print(point, "sent", sent, "receipts", len(after["t_ai_run_receipts"]), "command", state)


def abandoned(lab: Bench, crew: Crew, bank: tuple[Outside, Wire, dict[str, Any]], *orders: str) -> list[str]:
    """One Run for each payment. The bank has carried it out, and the worker died with the answers in its hands."""
    world, line, target = bank
    lab.serve(world.servers | {"bank": line.url})
    runs = [lab.ready(target, question([("pay", {"order": order, "amount": 1})])) for order in orders]
    victim = crew.worker(Faults("called:0.0"), slots=len(runs))
    crew.until(lambda: crew.all_held(victim) == set(runs), 100, "The worker did not pay")
    victim.kill()
    return runs


def quiet(world: Outside, line: Wire) -> tuple[int, int]:
    """What only an executor may cause: questions to the model, and actions on the wire."""
    return len(world.records("asked")), len(line.left)


def test_no_kill_of_a_settler_moves_the_cutoff(lab: Bench, crew: Crew, bank: tuple[Outside, Wire, dict[str, Any]]) -> None:
    world, line, _ = bank
    (run_id,) = abandoned(lab, crew, bank, "K-1")
    pace = {"busy": 0.2, "idle": 0.2, "turn": timedelta(seconds=2)}
    victims = [crew.settler(Faults(point), **pace).started() for point in ("asking", "answered", "told", "deciding")]
    for victim in victims:
        victim.freeze()
    heir = crew.settler(**pace).started()
    heir.freeze()
    before = quiet(world, line)
    assert lab.cancel(run_id) == "cancel_requested"
    cutoff = lab.run(run_id).cancel_cutoff
    for victim in victims:
        victim.thaw()
        assert crew.held(victim, 15) == run_id
        victim.kill()
        assert (lab.run(run_id).status, lab.run(run_id).cancel_cutoff) == ("cancel_requested", cutoff)
    heir.thaw()
    print("ended after", round(crew.until(ended(lab, [run_id]), 10, "Nobody took over"), 1))
    proof = lab.proof(run_id)
    assert proof["status"] == "cancelled" and lab.run(run_id).cancel_cutoff == cutoff and proof["events"].count("run.cancel_requested") == 1
    assert quiet(world, line) == before and outcome(world, line, lab, run_id, "K-1")[2:] == (1, 1, 1, 1)


def test_two_hundred_cancellations_at_once_end_in_time(lab: Bench, crew: Crew, bank: tuple[Outside, Wire, dict[str, Any]]) -> None:
    """Nobody will ever know about most of them. The bank knows about the others, and they are cancelled last."""
    world, line, target = bank
    known = abandoned(lab, crew, bank, *(f"L-{number}" for number in range(40)))
    lost = [lab.take(lab.ready(target, question())) for _ in range(160)]

    async def together(sessions: Sessions, call: Callable[[AsyncSession, str], Awaitable[Any]], runs: list[str]) -> None:
        async def one(run_id: str) -> None:
            async with free, sessions() as db, db.begin():
                await call(db, run_id)

        free = asyncio.Semaphore(8)
        await asyncio.gather(*(one(run_id) for run_id in runs))

    async def allow(sessions: Sessions) -> None:
        free = asyncio.Semaphore(8)

        async def one(held: Held) -> None:
            async with free:
                await pay_later(lab, sessions, held, held.run_id)

        await asyncio.gather(*(one(held) for held in lost))

    lab.hosted(allow)
    for _ in range(2):
        crew.settler().started()
    before, unknown = quiet(world, line), [held.run_id for held in lost]
    lab.hosted(lambda sessions: together(sessions, lab.cancelling, [*unknown, *known]))
    crew.until(ended(lab, [*unknown, *known]), 60, "Some cancellations did not end")
    ends = {run_id: lab.run(run_id) for run_id in (*unknown, *known)}
    took = {run_id: (run.terminal_at - run.cancel_at).total_seconds() for run_id, run in ends.items() if run.terminal_at and run.cancel_at}
    late = sorted(took[run_id] - 30 for run_id in unknown)
    found = sorted(took[run_id] for run_id in known)
    print("unknown, after the cutoff:", round(late[80], 1), round(late[-1], 1), "found, after the request:", round(found[20], 1), round(found[-1], 1))
    assert {ends[run_id].status for run_id in unknown} == {"interrupted"} and late[0] >= 0 and late[-1] < 10
    # Those that will never be found do not use up the questions.
    assert {ends[run_id].status for run_id in known} == {"cancelled"}
    assert quiet(world, line) == before and all(outcome(world, line, lab, run_id, f"L-{number}")[2:] == (1, 1, 1, 1) for number, run_id in enumerate(known))


@pytest.mark.parametrize("point", ["asking", "answered", "deciding"])
def test_a_frozen_settler_changes_nothing_when_it_wakes_up(lab: Bench, crew: Crew, bank: tuple[Outside, Wire, dict[str, Any]], point: str) -> None:
    world, line, _ = bank
    (run_id,) = abandoned(lab, crew, bank, "W-1")
    pace = {"busy": 0.2, "idle": 0.2, "turn": timedelta(seconds=2)}
    frozen = crew.settler(Faults(point, stay=1), **pace).started()
    heir = crew.settler(**pace).started()
    heir.freeze()
    before = quiet(world, line)
    assert lab.cancel(run_id) == "cancel_requested" and crew.held(frozen, 15) == run_id
    frozen.freeze()
    heir.thaw()
    # PostgreSQL ends a transaction whose client has fallen silent, and with it the locks.
    print(point, "ended after", round(crew.until(ended(lab, [run_id]), 15, "The frozen settler blocks the Run"), 1))
    end = lab.rows(run_id)
    frozen.thaw()
    time.sleep(3)
    after = lab.rows(run_id)
    # The same answer again is the same receipt.
    assert after == end and lab.proof(run_id)["status"] == "cancelled" and frozen.process.is_alive()
    assert quiet(world, line) == before and outcome(world, line, lab, run_id, "W-1")[2:] == (1, 1, 1, 1)


def test_a_cancellation_ends_in_time_without_any_notification(lab: Bench, crew: Crew, bank: tuple[Outside, Wire, dict[str, Any]], valkey: Valkey) -> None:
    """The real limits. One action is found, one never is, and for one Run every settler was away behind its cutoff."""
    world, line, _ = bank
    found, never, late = abandoned(lab, crew, bank, "T-1", "hidden-T-2", "hidden-T-3")
    valkey.switch("refuse")
    assert lab.cancel(late) == "cancel_requested"
    lab.cut_off(late)
    before = quiet(world, line)
    started = time.monotonic()
    first = crew.settler().started()
    print("started after", round(time.monotonic() - started, 1))
    print("made up for after", round(crew.until(ended(lab, [late]), 10, "Nobody ended the overdue Run"), 1))
    crew.settler()
    assert lab.cancel(found) == lab.cancel(never) == "cancel_requested"
    print("found after", round(crew.until(ended(lab, [found]), 15, "The evidence was not found"), 1))
    print("given up after", round(crew.until(ended(lab, [never]), 40, "The cutoff was missed"), 1))
    assert {run_id: outcome(world, line, lab, run_id, order) for run_id, order in ((found, "T-1"), (never, "hidden-T-2"), (late, "hidden-T-3"))} == {
        found: ("cancelled", None, 1, 1, 1, 1),
        never: (*UNKNOWN, 1, 1, 1, 1),
        late: (*UNKNOWN, 1, 1, 1, 1),
    }
    row = lab.run(never)
    assert row.terminal_at is not None and row.cancel_cutoff is not None and row.cancel_at is not None
    assert timedelta() <= row.terminal_at - row.cancel_cutoff < timedelta(seconds=10) and row.cancel_cutoff - row.cancel_at == timedelta(seconds=30)
    assert quiet(world, line) == before and first.process.is_alive()


def spoken(lab: Bench, run_id: str) -> dict[int, str]:
    with lab.engine.connect() as reader:
        return {row.turn: row.document for row in reader.execute(sa.select(RunTurn.turn, RunTurn.document).where(RunTurn.run_id == run_id))}


def test_a_frozen_worker_is_replaced_and_changes_nothing(lab: Bench, crew: Crew) -> None:
    first, second = answered(lab, lab.canvas(full()), 2)
    frozen = crew.worker(Faults("node:" + COUNT), slots=1, **FAST)
    run_id = crew.held(frozen)
    other = second if run_id == first else first
    frozen.freeze()
    crew.worker(**FAST).started()
    crew.until(ended(lab, [first, second]), 30, "The frozen worker blocks its Run")
    before = lab.rows(run_id)
    correct(lab, other)
    assert correct(lab, run_id)["fence"] == 6
    frozen.thaw()
    crew.until(lambda: "reason=lost" in frozen.text and "result=stopped" in frozen.text, 20, "The old executor did not notice")
    assert lab.rows(run_id) == before
    # It is a healthy process, and works on.
    assert frozen.process.is_alive()


def test_a_slow_worker_keeps_its_run(lab: Bench, crew: Crew) -> None:
    """Two hosts compete all the time while one graph takes several leases."""
    runs = answered(lab, lab.canvas(full()), 3)
    workers = [crew.worker(Faults(slow=2.5), **FAST) for _ in range(2)]
    crew.until(ended(lab, runs), 100, "The slow Runs did not end")
    for run_id in runs:
        assert correct(lab, run_id)["fence"] == 4
        assert crew.calls(run_id) == INVOKED
    assert all("lost" not in member.text for member in workers)


def test_a_graph_that_kills_its_host_ends_and_others_go_on(lab: Bench, crew: Crew) -> None:
    poison, healthy = answered(lab, lab.canvas(full()), 1), answered(lab, lab.canvas(small()), 6)
    crashes = 0
    member = crew.worker(Faults(crash=BAD), **FAST)
    deadline = time.monotonic() + 100
    while not ended(lab, poison + healthy)():
        assert time.monotonic() < deadline, "The poisonous Run never ends"
        if not member.process.is_alive():
            # What a service manager would do.
            assert member.process.exitcode == 9, member.text[-2000:]
            crashes += 1
            member = crew.worker(Faults(crash=BAD), **FAST)
        time.sleep(0.1)
    proof = lab.proof(poison[0])
    assert (proof["status"], proof["code"]) == ("interrupted", "no_progress")
    assert crashes == 1 + MAX_TAKEOVERS == crew.calls(poison[0])[BAD]
    for run_id in healthy:
        correct(lab, run_id, ANSWER)


def test_lost_permission_stops_a_running_node_and_signing_out_does_not(lab: Bench, crew: Crew) -> None:
    """The real limits, because the time to stop is a promise."""
    shared, private = lab.canvas(full()), lab.canvas(full())
    (withdrawn,), (kept,) = answered(lab, shared, 1), answered(lab, private, 1)
    for _ in range(2):
        crew.worker(Faults("node:" + COUNT), slots=1)
    crew.until(lambda: len(crew.reached()) == 2, 100, "The nodes did not start")
    lab.update(User, User.id == lab.owner, access_token="INVALID_" + uuid4().hex)
    lab.update(UserCanvasVersion, UserCanvasVersion.id == shared["revision"], release=False)
    print("withdrawn after", round(crew.until(ended(lab, [withdrawn]), 15, "The withdrawn Run goes on"), 1))
    assert lab.run(kept).status == "running" and lab.lease(kept).takeovers == 0
    lab.update(User, User.id == lab.owner, is_active=False)
    print("disabled after", round(crew.until(ended(lab, [kept]), 15, "The Run of a disabled person goes on"), 1))
    for run_id in (withdrawn, kept):
        proof = lab.proof(run_id)
        assert (proof["status"], proof["reason"], proof["answer"]) == ("cancelled", "revoked", None)


def test_a_cancelled_run_stops_its_executor(lab: Bench, crew: Crew) -> None:
    (run_id,) = answered(lab, lab.canvas(full()), 1)
    member = crew.worker(Faults("node:" + COUNT), **FAST)
    assert crew.held(member) == run_id and lab.cancel(run_id) == "cancelled"
    before = lab.rows(run_id)
    crew.until(lambda: "result=stopped" in member.text, 10, "The executor did not notice")
    assert lab.rows(run_id) == before and lab.proof(run_id)["events"][-2:] == ["run.cancel_requested", "run.cancelled"]
    assert member.process.is_alive()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows can only kill a process")
def test_an_orderly_stop_hands_over_at_once(lab: Bench, crew: Crew) -> None:
    runs = answered(lab, lab.canvas(full()), 3)
    heir = crew.spare(**FAST)
    leaver = crew.worker(Faults(slow=1.5), lease=FAST["lease"] * 20)
    crew.until(lambda: all(lab.run(run_id).status == "running" for run_id in runs), 100, "The worker took nothing")
    heir.thaw()
    assert leaver.leave() == 0
    crew.until(ended(lab, runs), 20, "Nobody continued before the lease ended")
    for run_id in runs:
        assert correct(lab, run_id)["takeovers"] == 0
        # Every step was finished before it was handed over.
        assert crew.calls(run_id) == INVOKED


def test_a_node_that_never_ends_costs_the_process_and_not_the_run(lab: Bench, crew: Crew) -> None:
    (run_id,) = answered(lab, lab.canvas(full()), 1)
    stuck = crew.worker(Faults("node:" + COUNT, deaf=True), **FAST, step=3.0, exit=2.0)
    stuck.ending = True
    assert crew.held(stuck) == run_id
    stuck.process.join(30)
    assert stuck.process.exitcode == 3 and "run_event=executor_stuck" in stuck.text
    crew.worker(**FAST)
    crew.until(ended(lab, [run_id]), 100, "The Run of the stuck process was lost")
    assert correct(lab, run_id)["takeovers"] == 0
    assert crew.calls(run_id) - INVOKED == Counter([COUNT])


def test_an_older_worker_only_finishes_its_own_runs(lab: Bench, crew: Crew) -> None:
    (mine,), fresh, foreign = answered(lab, lab.canvas(full()), 1), lab.start(lab.canvas(small())), answered(lab, lab.canvas(small()), 1)[0]
    lab.update(RunLease, RunLease.run_id == foreign, engine=1)
    crew.worker(drain=True, **FAST)
    crew.until(ended(lab, [mine]), 100, "The draining worker did not finish")
    correct(lab, mine)
    time.sleep(3)
    assert lab.run(fresh).status == "queued" and lab.run(foreign).status == "queued"
    crew.worker(**FAST)
    crew.until(lambda: lab.run(fresh).status == "waiting_input", 100, "The new worker did not start the new Run")
    assert lab.run(foreign).status == "queued"
    assert crew.retire(1) == 0
    assert (lab.proof(foreign)["status"], lab.proof(foreign)["reason"]) == ("cancelled", "engine_retired")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows can only kill a process")
def test_the_commands_of_an_operator_run_a_ledger(lab: Bench, crew: Crew) -> None:
    with lab.engine.begin() as db:
        db.execute(sa.delete(RunIssuer))
    for mode in ("drain", "open"):
        with crew.command("gate", mode) as gate:
            assert gate.wait(60) == 0
        with lab.engine.connect() as reader:
            assert reader.execute(sa.select(RunIssuer.generation, RunIssuer.mode)).one() == (lab.generation, mode)
    (run_id,) = answered(lab, lab.canvas(full()), 1)
    with crew.command("worker", "--slots", "2") as worker, crew.command("dispatcher") as sender, crew.command("settler") as settler:
        crew.until(lambda: lab.run(run_id).terminal_at is not None and not unsent(lab), 100, "The commands did nothing")
        # The process that only closes Runs is a small one.
        sizes = {name: psutil.Process(process.pid).memory_info().rss >> 20 for name, process in (("worker", worker), ("dispatcher", sender), ("settler", settler))}
        print("MiB", sizes)
        assert sizes["settler"] < 300 < sizes["worker"]
        for process in (worker, sender, settler):
            process.terminate()
            assert process.wait(30) == 0
    correct(lab, run_id)
    logs = [path.read_text(encoding="utf-8") for path in crew.folder.glob("*-command.log")]
    assert len(logs) == 4 and all("run_event=" in log and PRIVATE not in log and SAID not in log for log in logs)


def unsent(lab: Bench) -> int:
    with lab.engine.connect() as reader:
        return int(reader.scalar(sa.select(sa.func.count()).select_from(RunOutbox).where(RunOutbox.published_at.is_(None))) or 0)


def noticed(valkey: Valkey, lab: Bench) -> dict[str, list[tuple[str, int]]]:
    with valkey.direct() as client:
        return {topic: [(fields["run_id"], int(fields["seq"])) for _, fields in client.xrange(name)] for topic, name in streams(lab.generation).items()}


@pytest.mark.parametrize("mode", ["refuse", "silent"])
def test_runs_do_not_need_valkey(lab: Bench, crew: Crew, valkey: Valkey, mode: Any) -> None:
    runs = answered(lab, lab.canvas(full()), 4)
    workers: list[Member] = [crew.worker(Faults(slow=1.5), **FAST) for _ in range(2)]
    sender = crew.dispatcher()
    for member in (*workers, sender):
        member.started()
    # In the middle of the work, and for the rest of it.
    valkey.switch(mode)
    crew.until(ended(lab, runs), 60, "A Run needs Valkey")
    for run_id in runs:
        assert correct(lab, run_id)["takeovers"] == 0
        assert crew.calls(run_id) == INVOKED
    assert all(member.process.is_alive() for member in (*workers, sender)) and unsent(lab)
    valkey.switch("forward")
    crew.until(lambda: unsent(lab) == 0, 90, "Some notifications were never sent")
    with lab.engine.connect() as reader:
        everything = {tuple(row) for row in reader.execute(sa.select(RunEvent.run_id, RunEvent.seq))}
    assert {*noticed(valkey, lab)["event"]} == everything


def test_hints_start_work_at_once_and_survive_a_lost_stream(lab: Bench, crew: Crew, valkey: Valkey) -> None:
    """The scan is so slow here that only a hint can be the reason."""
    crew.worker(scan=600.0).started()
    crew.dispatcher().started()
    target = lab.canvas(small())
    names = streams(lab.generation)

    def quick() -> float:
        run_id = lab.start(target)
        return crew.until(lambda: lab.run(run_id).status == "waiting_input", 15, "The hint had no effect")

    with valkey.direct() as client:
        crew.until(lambda: client.exists(names["ready"]) and client.xinfo_groups(names["ready"]), 30, "The worker does not listen")
        print("started after", [round(quick(), 2) for _ in range(3)])
        for lose in (lambda: client.delete(*names.values()), lambda: client.xgroup_destroy(names["ready"], "workers"), lambda: client.xtrim(names["ready"], maxlen=0)):
            lose()
            crew.until(lambda: client.exists(names["ready"]) and client.xinfo_groups(names["ready"]), 15, "The group was not made again")
            quick()
        # Nothing waits for an acknowledgement that nobody would give.
        assert client.xinfo_groups(names["ready"])[0]["pending"] == 0
