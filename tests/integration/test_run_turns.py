"""Model turns in PostgreSQL: which writes exist, who may still make them, and what remains of them."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa

from agent.canvas import Graph
from agent.progress import CallResult, ProgressError, ProgressUnreadable, ToolRequest, ToolTarget
from api.db.run_models import RunCommand, RunIssuer, RunPermit, RunReceipt, RunSend, RunToolCall, RunTurn
from api.run_platform import maintenance
from api.run_platform.commands import Refused
from api.run_platform.lease import Held
from api.run_platform.progress import PostgresJournal, Sessions
from api.run_platform.tools import NO_TOOLS
from api.run_platform.turns import TurnJournal
from core.utils.redis_conn import REDIS_CONN
from tests.support.agent_turns import AGENT, Controlled, Message, controlled_agent, rounds, says, tool_calls
from tests.support.run_bench import READS, Bench, bench, working

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def shared(tmp_path_factory: pytest.TempPathFactory, postgres_service: None) -> Iterator[Bench]:
    with bench(tmp_path_factory.mktemp("turns")) as value:
        yield value


@pytest.fixture(autouse=True)
def quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Graph, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)


def restless(number: int, messages: list[Message]) -> Message:
    return tool_calls(("look", {"n": number}), ("find", {"n": number}), number=number) if rounds(messages) < 2 else says("done")


def turns(b: Bench, run_id: str) -> dict[int, str]:
    with b.engine.connect() as reader:
        return {row.turn: row.document for row in reader.execute(sa.select(RunTurn.turn, RunTurn.document).where(RunTurn.run_id == run_id))}


def results(b: Bench, run_id: str) -> dict[tuple[int, int], str | None]:
    with b.engine.connect() as reader:
        return {(row.turn, row.slot): row.document for row in reader.execute(sa.select(RunToolCall.turn, RunToolCall.slot, RunToolCall.document).where(RunToolCall.run_id == run_id))}


def nothing_was_sent(b: Bench) -> None:
    with b.engine.connect() as reader:
        for model in (RunCommand, RunPermit, RunSend, RunReceipt):
            assert reader.scalar(sa.select(sa.func.count()).select_from(model)) == 0


class Lost(Exception):
    """The process ended here."""


def losing(patch: pytest.MonkeyPatch, method: str, number: int, *, committed: bool) -> None:
    """End the process around this write. Everything behind it never happens."""
    original, count = getattr(TurnJournal, method), 0

    async def write(self: TurnJournal, *args: Any) -> Any:
        nonlocal count
        count += 1
        if count != number:
            return await original(self, *args)
        if committed:
            await original(self, *args)
        raise Lost

    patch.setattr(TurnJournal, method, write)


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize(("method", "number"), [("turn", 1), ("perform", 1), ("_save", 1), ("_save", 2), ("turn", 2), ("perform", 4), ("_save", 4), ("turn", 3)])
def test_a_saved_turn_outlives_its_host(shared: Bench, monkeypatch: pytest.MonkeyPatch, method: str, number: int, committed: bool) -> None:
    control = Controlled(restless)
    controlled_agent(monkeypatch, control)
    held = shared.take(shared.ready(shared.canvas(working())))
    with monkeypatch.context() as patch:
        losing(patch, method, number, committed=committed)
        with pytest.raises(ProgressError):
            shared.execute(held)
    before, known, asked = turns(shared, held.run_id), results(shared, held.run_id), len(control.asked)
    unsaved = len(control.called) - sum(text is not None for text in known.values())
    assert unsaved >= (method == "_save" and not committed)
    shared.expire(held.run_id)
    heir = shared.take(held.run_id, owner="next")
    assert shared.proof(held.run_id)["takeovers"] == 1
    assert shared.execute(heir) == "finished"
    after = turns(shared, held.run_id)
    assert before.items() <= after.items() and {place: text for place, text in known.items() if text}.items() <= results(shared, held.run_id).items()
    assert len(after) == 3 and len(control.asked) == (4 if method == "turn" and not committed else 3) and asked <= len(control.asked)
    # What the tools got is what the saved turns say, and only an unsaved result is read again.
    wanted = [json.loads(call["arguments"])["n"] for number in (0, 1) for call in json.loads(after[number])["calls"]]
    assert {args["n"] for _, _, args in control.called} == {*wanted}
    assert len(control.called) == 4 + unsaved
    assert json.loads(after[2])["content"] == "done"
    nothing_was_sent(shared)
    # The graph has moved on, and the turns stay as evidence until the history is erased.
    assert shared.proof(held.run_id)["takeovers"] == 0


def test_a_saved_turn_counts_as_progress(shared: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    """A host that dies once per turn is no reason to give up."""
    control = Controlled(lambda number, messages: tool_calls(("look", {"n": rounds(messages)}), number=rounds(messages)) if rounds(messages) < 4 else says("done"))
    controlled_agent(monkeypatch, control)
    run_id = shared.ready(shared.canvas(working()))
    for number in range(5):
        held = shared.take(run_id)
        assert shared.lease(run_id).takeovers == (1 if number else 0)
        with monkeypatch.context() as patch:
            losing(patch, "turn", 1, committed=True)
            with pytest.raises(ProgressError):
                shared.execute(held)
        assert shared.lease(run_id).takeovers == 0 and len(turns(shared, run_id)) == number + 1
        shared.expire(run_id)
    assert shared.execute(shared.take(run_id)) == "finished"
    assert len(control.asked) == 5 and len(control.called) == 4


@pytest.fixture
def halfway(shared: Bench, monkeypatch: pytest.MonkeyPatch) -> tuple[Held, Controlled]:
    """The first reply is saved, and none of its two results."""
    control = Controlled(restless)
    controlled_agent(monkeypatch, control)
    held = shared.take(shared.ready(shared.canvas(working())))
    with monkeypatch.context() as patch:
        losing(patch, "turn", 1, committed=True)
        with pytest.raises(ProgressError):
            shared.execute(held)
    return held, control


def requests(step: int, *arguments: dict[str, Any]) -> tuple[ToolRequest, ...]:
    return tuple(ToolRequest(step, AGENT, 1, slot, ToolTarget("mcp-a", "look", None), args, None, lambda result: json.dumps(result.fields())) for slot, args in enumerate(arguments))


def test_an_old_host_saves_neither_turns_nor_results(shared: Bench, halfway: tuple[Held, Controlled]) -> None:
    held, _ = halfway
    step = shared.proof(held.run_id)["step"]
    invoked: list[int] = []

    async def read() -> CallResult:
        invoked.append(1)
        return CallResult("text", "late")

    def attempt(owner: Held, step: int) -> None:
        async def both(sessions: Sessions) -> None:
            journal = PostgresJournal(sessions, shared.access, shared.generation, owner, working(), READS)
            ask = requests(step, {"n": 1})
            with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
                await journal.turn(step, AGENT, 1, "{}", ask)
            with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
                await journal.perform(ask[0], read)

        shared.hosted(both)

    # The right host at another step, then a host without a lease, then one that has been replaced.
    for change, asked in ((lambda: None, step + 1), (lambda: shared.expire(held.run_id), step), (lambda: shared.take(held.run_id, owner="next"), step)):
        change()
        before = shared.rows(held.run_id)
        attempt(held, asked)
        assert shared.rows(held.run_id) == before
    # Not even a read is started by somebody who may not save it.
    assert invoked == []


def test_a_result_that_comes_back_too_late_is_not_saved(shared: Bench, halfway: tuple[Held, Controlled]) -> None:
    held, _ = halfway
    ask = requests(shared.proof(held.run_id)["step"], {"n": 1})[0]
    first = ToolRequest(ask.step, ask.node, 0, 0, ask.target, ask.arguments, None, ask.render)
    before = results(shared, held.run_id)

    async def read() -> CallResult:
        shared.expire(held.run_id)
        return CallResult("text", "late")

    with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
        shared.hosted(lambda sessions: PostgresJournal(sessions, shared.access, shared.generation, held, working(), READS).perform(first, read))
    assert results(shared, held.run_id) == before and not any(before.values())


def test_an_undeclared_tool_holds_its_batch(shared: Bench, halfway: tuple[Held, Controlled]) -> None:
    held, _ = halfway
    step = shared.proof(held.run_id)["step"]

    async def save(sessions: Sessions) -> Any:
        journal = PostgresJournal(sessions, shared.access, shared.generation, held, working(), NO_TOOLS)
        return await journal.turn(step, AGENT, 1, "{}", requests(step, {"n": 1}, {"n": 2}))

    saved = shared.hosted(save)
    assert [CallResult.of(json.loads(saved.results[slot])).text for slot in (0, 1)] == ["This tool may not be used here."] * 2
    assert {place: text for place, text in results(shared, held.run_id).items() if place[0] == 1} == {(1, 0): saved.results[0], (1, 1): saved.results[1]}


@pytest.mark.parametrize("damage", ["turn", "result", "orphan"])
def test_damaged_turns_stop_before_anything_starts(shared: Bench, halfway: tuple[Held, Controlled], damage: str) -> None:
    held, control = halfway
    control.asked.clear()
    if damage == "turn":
        shared.update(RunTurn, RunTurn.run_id == held.run_id, document=RunTurn.document + " ")
    elif damage == "result":
        shared.update(RunToolCall, RunToolCall.run_id == held.run_id, RunToolCall.slot == 0, document="{}", digest="0" * 64, saved_at=sa.func.now())
    else:
        with shared.engine.begin() as db:
            db.execute(sa.delete(RunTurn).where(RunTurn.run_id == held.run_id))
    with pytest.raises(ProgressUnreadable):
        shared.execute(held)
    assert control.asked == [] and control.called == []


def test_erasure_forgets_what_was_said_and_keeps_which_tool(shared: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    controlled_agent(monkeypatch, Controlled(restless))
    held = shared.take(shared.ready(shared.canvas(working())))
    assert shared.execute(held) == "finished"
    assert shared.cancel(held.run_id) == "cancelled" and len(turns(shared, held.run_id)) == 3
    scope = shared.run(held.run_id).scope_id
    shared.update(RunIssuer, mode="drain")
    try:
        shared.host(lambda db: maintenance.erase_closed_scope(db, shared.generation, scope))
    finally:
        shared.update(RunIssuer, mode="open")
    assert turns(shared, held.run_id) == {}
    with shared.engine.connect() as reader:
        rows = reader.execute(sa.select(RunToolCall).where(RunToolCall.run_id == held.run_id)).all()
    assert len(rows) == 4 and {row.tool for row in rows} == {"mcp-a/look", "mcp-a/find"}
    assert all(row.document is None and row.digest is None and row.saved_at is not None for row in rows)
