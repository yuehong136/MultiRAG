"""What an answer proves, and when a call may leave a session."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from agent.journal import CallResult, ProgressError, ProgressUnsavable, ToolRequest, ToolTarget
from agent.model_turns import AgentTurns, Halted
from api.run_platform.evidence import Finding, answered, looked_up
from api.run_platform.execution import Execution
from api.run_platform.gate import Gate
from api.run_platform.sending import Sending
from api.run_platform.tools import Action, ToolPolicy
from common.exceptions import ToolError
from common.mcp_tool_call_conn import Departure, MCPToolCallSession, send_gate
from tests.support.mcp_session import bare_session

PAY = Action("bank-1", "pay", "status", "number", key=("order",), refusals=frozenset({"limit_exceeded"}))


def result(content: Any, *, error: bool = False) -> Any:
    return SimpleNamespace(structured_content=content, is_error=error)


ANSWERS: dict[str, tuple[Any, str | None, str | None]] = {
    "number": (result({"number": "P-1"}), "applied", "P-1"),
    "wrapped": (result({"result": {"number": 7}}), "applied", "7"),
    "refused": (result({"code": "limit_exceeded"}), "not_applied", None),
    "refused as an error": (result({"code": "limit_exceeded"}, error=True), "not_applied", None),
    "other code": (result({"code": "busy"}), None, None),
    "both": (result({"number": "P-1", "code": "limit_exceeded"}), None, None),
    "number in an error": (result({"number": "P-1"}, error=True), None, None),
    "only text": (result(None), None, None),
    "empty number": (result({"number": " "}), None, None),
    "true": (result({"number": True}), None, None),
    "a list": (result({"number": ["P-1"]}), None, None),
}


@pytest.mark.parametrize("case", ANSWERS)
def test_only_a_declared_answer_proves_something(case: str) -> None:
    given, verdict, reference = ANSWERS[case]
    finding = answered(PAY, Departure(given), first=True)
    assert (finding.verdict, finding.reference, finding.source) == (verdict, reference, "response") if finding else verdict is None
    # An empty or refusing lookup never proves that nothing will happen.
    # A repeated request can only tell that the action has been carried out.
    again = answered(PAY, Departure(given), first=False)
    assert again == (finding if verdict == "applied" else None)
    found = looked_up(PAY, Departure(given))
    assert (found is not None) == (reference is not None or case == "both") and (found is None or found.verdict == "applied")


def test_a_number_is_kept_short_and_printable() -> None:
    finding = answered(PAY, Departure(result({"number": "P\n-1" + "9" * 400})), first=True)
    assert finding is not None and finding.reference is not None and finding.reference.startswith("P-19") and len(finding.reference) == 256


async def test_what_the_connection_shows_of_a_call() -> None:
    async def seen(*events: str, status: int | None = None) -> Departure:
        value = Departure(status=status)
        for event in events:
            await value.trace(event, {})
        return value

    away = await seen("connection.connect_tcp.started", "connection.connect_tcp.failed")
    assert away.never_left and answered(PAY, away, first=True) == Finding("not_applied")
    assert (await seen("connection.start_tls.failed")).never_left
    # One byte is enough to know nothing.
    for events in (("http11.send_request_headers.started", "connection.connect_tcp.failed"), ("connection.connect_tcp.failed", "http2.send_request_headers.started"), ()):
        value = await seen(*events)
        assert not value.never_left and answered(PAY, value, first=True) is None
    for status, verdict in ((401, "not_applied"), (403, "not_applied"), (404, None), (409, None), (500, None), (None, None)):
        finding = answered(PAY, await seen("http11.send_request_headers.started", status=status), first=True)
        assert (finding.verdict if finding else None) == verdict
    # Of a repeated request this says nothing about the first one.
    assert answered(PAY, away, first=False) is None and answered(PAY, await seen(status=403), first=False) is None


class Wired:
    """The SDK session behind a wrapper."""

    def __init__(self) -> None:
        self.called: list[tuple[str, Any]] = []

    async def call_tool(self, name: str, arguments: Any, **_: Any) -> str:
        self.called.append((name, arguments))
        return "answer"


async def call(session: MCPToolCallSession, name: str, arguments: Any) -> Any:
    return await session._call_mcp_server("tool_call", request_timeout=5, name=name, arguments=arguments)


def connected() -> tuple[MCPToolCallSession, Wired]:
    session, wired = bare_session(), Wired()
    session._client = SimpleNamespace(session=wired)
    session._initialized.set()
    return session, wired


async def test_a_session_without_a_gate_passes_everything_on() -> None:
    session, wired = connected()
    given = {"order": "A-1"}
    assert await call(session, "pay", given) == "answer" and await call(session, "ping", None) == "answer"
    assert wired.called == [("pay", given), ("ping", None)] and wired.called[0][1] is given


async def test_a_gate_opens_once_for_its_tool() -> None:
    session, wired = connected()

    async def allow(arguments: dict[str, Any]) -> dict[str, Any]:
        return arguments | {"request": "c-1"}

    gate = Gate("pay", allow)
    with send_gate(gate):
        with pytest.raises(ToolError):
            await call(session, "other", {})
        assert gate.seen is None and wired.called == []
        assert await call(session, "pay", {"order": "A-1"}) == "answer"
        with pytest.raises(ToolError):
            await call(session, "pay", {"order": "A-1"})
    assert wired.called == [("pay", {"order": "A-1", "request": "c-1"})]
    assert gate.seen is not None and gate.seen.result == "answer"


@pytest.mark.parametrize("why", ["shut", "refused", "late", "left alone"])
async def test_a_call_that_may_not_leave_stays(monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    session, wired = connected()

    async def allow(arguments: dict[str, Any]) -> dict[str, Any]:
        if why == "refused":
            raise ProgressError("no")
        if why == "late":
            monkeypatch.setattr("api.run_platform.gate.SEND_WITHIN", timedelta(seconds=-1))
        if why == "left alone":
            gate.shut()
        return arguments

    gate = Gate("pay", allow)
    if why == "shut":
        gate.shut()
    with send_gate(gate), pytest.raises(ProgressError if why == "refused" else ToolError):
        await call(session, "pay", {"order": "A-1"})
    assert wired.called == [] and gate.seen is None and (gate.failure is not None) == (why == "refused")


def test_a_session_that_ignores_the_gate_gets_no_action() -> None:
    request = ToolRequest(1, "Agent:a", 0, 0, ToolTarget("bank", "pay", SimpleNamespace()), {"order": "A-1"}, None, lambda value: json.dumps(value.fields()))
    policy = ToolPolicy("bank", "pay", "side_effect", "single_use", PAY)

    async def never() -> CallResult:
        raise AssertionError

    with pytest.raises(ProgressUnsavable):
        Sending(object.__new__(Execution), request, policy, "c-1", never)


async def test_a_failed_call_waits_for_the_others_of_its_batch() -> None:
    """The caller cancels the batch and closes its sessions as soon as one call raises."""
    turns = AgentTurns(SimpleNamespace(turns={}), "Agent:a", {})  # type: ignore[arg-type]
    turns._running = 3
    ended: list[int] = []

    async def fake(turn: int, slot: int, invoke: Any) -> Any:
        await asyncio.sleep(slot / 50)
        ended.append(slot)
        if slot < 2:
            raise Halted(ProgressError(str(slot)))
        return "done"

    turns._call = fake  # type: ignore[method-assign]
    tasks = [asyncio.create_task(turns.call(0, slot, fake)) for slot in range(3)]
    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
    assert ended == [0, 1, 2] and tasks[2] in done
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert [str(value.reason) if isinstance(value, Halted) else value for value in results] == ["0", "1", "done"]
