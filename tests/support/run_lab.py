"""A bench with a model, a bank and a wire between them that can fail."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa

from agent.canvas import Graph
from agent.progress import CallResult, ProgressError, SavedTurn, ToolRequest, ToolTarget
from api.db.run_models import RunCommand, RunPermit, RunReceipt, RunSend, RunToolCall, RunTurn
from api.run_platform import sending
from api.run_platform.commands import Refused
from api.run_platform.execution import Sessions
from api.run_platform.lease import Held
from api.run_platform.preflight import GraphRefused
from api.run_platform.tools import Tools
from api.run_platform.turns import TurnJournal
from common.constants import MCPServerType
from core.utils.redis_conn import REDIS_CONN
from tests.compat.mcp.loopback_transport import fixture_destinations
from tests.support.agent_turns import AGENT, configured_agent
from tests.support.run_bench import BANK, Bench, bench, working
from tests.support.run_outside import Outside, outside, question
from tests.support.run_wire import Wire, wire

Call = tuple[str, dict[str, Any] | str]


@dataclass
class Lab:
    b: Bench
    world: Outside
    wire: Wire
    target: dict[str, Any]

    def ready(self, *plan: list[Call]) -> str:
        return self.b.ready(self.target, question(*plan))

    def take(self, run_id: str) -> Held:
        return self.b.take(run_id, owner=uuid4().hex[:8])

    def start(self, *plan: list[Call]) -> Held:
        return self.take(self.ready(*plan))

    def execute(self, held: Held) -> str:
        """The result of one executor. Its own end is part of the test."""
        try:
            return self.b.execute(held)
        except (ProgressError, Refused, GraphRefused) as error:
            return type(error).__name__

    def heir(self, run_id: str) -> Held:
        self.b.expire(run_id)
        return self.take(run_id)

    def counts(self, key: str) -> tuple[int, int, int, int]:
        """Permits, requests on the wire, requests at the bank, and effects."""
        with self.b.engine.connect() as reader:
            permits = reader.scalar(sa.select(sa.func.count()).select_from(RunPermit).where(RunPermit.command_id.in_(self.keys(key)))) or 0
        received, effects = (sum(record.get("key") == key for record in self.world.records(file)) for file in ("received", "effects"))
        return permits, self.wire.sent(key), received, effects

    def keys(self, key: str) -> set[str]:
        """The commands whose turn names this document."""
        with self.b.engine.connect() as reader:
            same = [getattr(RunTurn, name) == getattr(RunToolCall, name) for name in ("run_id", "step", "node_id", "turn")]
            rows = reader.execute(sa.select(RunToolCall.command_id, RunToolCall.slot, RunTurn.document).join(RunTurn, sa.and_(*same)).where(RunToolCall.command_id.is_not(None)))
            return {row.command_id for row in rows if key in (row.command_id, json.loads(json.loads(row.document)["calls"][row.slot]["arguments"]).get("order"))}

    def commands(self, *run_ids: str) -> list[Any]:
        query = sa.select(RunCommand.__table__).order_by(RunCommand.created_at)
        with self.b.engine.connect() as reader:
            return list(reader.execute(query.where(RunCommand.run_id.in_(run_ids)) if run_ids else query))

    def told(self, run_id: str) -> dict[tuple[int, int], CallResult]:
        """What the model reads after each call."""
        with self.b.engine.connect() as reader:
            rows = reader.execute(sa.select(RunToolCall.turn, RunToolCall.slot, RunToolCall.document).where(RunToolCall.run_id == run_id, RunToolCall.document.is_not(None)))
            return {(row.turn, row.slot): CallResult.of(json.loads(row.document)) for row in rows}

    def receipts(self, run_id: str) -> list[tuple[str, str, str | None]]:
        with self.b.engine.connect() as reader:
            rows = reader.execute(sa.select(RunReceipt.source, RunReceipt.verdict, RunReceipt.reference).join(RunCommand).where(RunCommand.run_id == run_id).order_by(RunReceipt.observed_at))
            return [tuple(row) for row in rows]

    def sends(self, run_id: str) -> list[tuple[int, str | None]]:
        with self.b.engine.connect() as reader:
            rows = reader.execute(sa.select(RunSend.attempt, RunSend.outcome).join(RunPermit).join(RunCommand).where(RunCommand.run_id == run_id).order_by(RunSend.attempt))
            return [tuple(row) for row in rows]

    def looked(self, key: str) -> int:
        return sum(record["key"] == key for record in self.world.records("looked"))

    def end(self, run_id: str) -> tuple[str, str | None]:
        proof = self.b.proof(run_id)
        return proof["status"], proof["code"]

    @contextmanager
    def connected(self, patch: pytest.MonkeyPatch) -> Iterator[None]:
        """The model, the servers and the sessions are real. Only their addresses are given."""
        tools = self.b.tools
        patch.setattr(Graph, "is_canceled", lambda self: False)
        patch.setattr(REDIS_CONN, "delete", lambda *args: None)
        patch.setattr(sending, "RECONCILE", 4.0)
        urls = self.world.servers | {"bank": self.wire.url}
        configured_agent(patch.setattr, self.world.model, lambda key: SimpleNamespace(id=key, name=key, url=urls[key], server_type=MCPServerType.STREAMABLE_HTTP, headers={}, variables={}))
        with fixture_destinations([*urls.values()]):
            yield
        self.b.tools = tools


@contextmanager
def lab(folder: Path, tools: Tools) -> Iterator[Lab]:
    with bench(folder) as b, outside(folder / "outside") as world, wire(world.servers["bank"]) as line:
        b.tools = tools
        yield Lab(b, world, line, b.canvas(working(BANK)))


def number(kind: str = "A") -> str:
    return f"{kind}-{uuid4().hex[:12]}"


def pay(order: str, amount: int = 100, tool: str = "pay") -> Call:
    return tool, {"order": order, "amount": amount}


def paying(step: int, *orders: str) -> tuple[ToolRequest, ...]:
    """The batch of a model that pays all of these, without a model."""
    target = ToolTarget("bank", "pay", SimpleNamespace(obeys_send_gate=True))
    return tuple(ToolRequest(step, AGENT, 0, slot, target, {"order": order, "amount": 1}, None, lambda result: json.dumps(result.fields())) for slot, order in enumerate(orders))


async def register(b: Bench, sessions: Sessions, held: Held, step: int, *orders: str) -> SavedTurn:
    requests = paying(step, *orders)
    document = json.dumps({"calls": [{"arguments": json.dumps(request.arguments)} for request in requests]})
    return await TurnJournal(b.execution(sessions, held)).turn(step, AGENT, 0, document, requests)


class Lost(Exception):
    """The process ended here."""


def losing(patch: pytest.MonkeyPatch, owner: type, method: str, *, done: bool, first: Callable[[], None] = lambda: None) -> None:
    """End the process around this step. Everything behind it never happens."""
    original = getattr(owner, method)

    async def step(self: Any, *args: Any, **kwargs: Any) -> Any:
        if done:
            await original(self, *args, **kwargs)
        first()
        raise Lost

    patch.setattr(owner, method, step)
