"""Lose the process around every write of an Agent and compare what the model and the tools were given."""

from __future__ import annotations

import json
from collections import Counter
from types import SimpleNamespace
from typing import Any

import pytest

from agent.canvas import Graph
from agent.component.agent_with_tools import Agent
from agent.progress import CallResult, ModelUnsupported, ProgressUnreadable, ProgressUnsavable, ToolTarget
from common.exceptions import ToolError, UnknownToolOutcome
from core.llm import chat
from core.utils.redis_conn import REDIS_CONN
from tests.support.agent_turns import AGENT, END, Controlled, Message, agent_dsl, agent_params, controlled_agent, rounds, says, tool_calls
from tests.support.run_progress import Memory, answer, drive, run, state, story


@pytest.fixture(autouse=True)
def quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    def cache(*_: Any) -> None:
        pytest.fail("A saved run must not wait for the cache")

    monkeypatch.setattr(Graph, "is_canceled", lambda self: False)
    for name in ("get", "set_obj"):
        monkeypatch.setattr(REDIS_CONN, name, cache)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)


def steady(number: int, messages: list[Message]) -> Message:
    """Two reads at once, then one more, then the answer."""
    at = rounds(messages)
    if at == 0:
        return tool_calls(("look", {"n": 1}), ("find", {"n": 2}), number=0)
    return tool_calls(("look", {"n": 3}), number=1) if at == 1 else says("done")


def restless(number: int, messages: list[Message]) -> Message:
    """Asked again, this model wants something else."""
    at = rounds(messages)
    return tool_calls(("look", {"n": number}), ("find", {"n": number}), number=number) if at < 2 else says(f"done {number}")


def saved_texts(memory: Memory) -> dict[Any, str]:
    texts = {(node, number): turn.document for node, turns in memory.turns.items() for number, turn in turns.items()}
    return texts | {(node, number, slot): text for node, turns in memory.turns.items() for number, turn in turns.items() for slot, text in turn.results.items()}


async def test_every_crash_ends_like_a_run_that_never_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    dsl = agent_dsl()
    whole = Controlled(steady)
    controlled_agent(monkeypatch, whole)
    turns, memory = await drive(dsl)
    kinds = Counter(kind for kind, _, node in memory.log if node == AGENT)
    assert turns[-1].ended and (len(whole.asked), len(whole.called)) == (3, 3) and kinds == {"turn": 3, "call": 3, "result": 1}
    for place in range(1, memory.writes + 1):
        for committed in (False, True):
            again = Controlled(steady)
            controlled_agent(monkeypatch, again)
            parts, recovered = await drive(dsl, memory=Memory((place, committed)))
            assert len(parts) == 2 or (place == memory.writes and committed), (place, committed)
            assert story(parts) == story(turns) and state(parts[-1].canvas) == state(turns[-1].canvas), (place, committed)
            # Word for word, whatever part of it came from the saved turns.
            assert again.asked[-1] == whole.asked[-1]
            assert len(again.asked) <= len(whole.asked) + 1
            assert recovered.document is not None


async def test_a_saved_turn_never_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    dsl = agent_dsl()
    probe = Memory()
    controlled_agent(monkeypatch, Controlled(restless))
    await drive(dsl, memory=probe)
    checked = 0
    for place in range(1, probe.writes + 1):
        for committed in (False, True):
            control, memory = Controlled(restless), Memory((place, committed))
            controlled_agent(monkeypatch, control)
            first = await run(dsl, memory.progress(), query="run")
            before, asked, called = saved_texts(memory), len(control.asked), list(control.called)
            kept = {(node, number, slot) for node, turns in memory.turns.items() for number, turn in turns.items() for slot in turn.results}
            snapshots: list[dict[Any, str]] = []
            original = memory._next

            def remember(*args: Any, step: Any = original, into: Any = snapshots, of: Memory = memory) -> None:
                into.append(saved_texts(of))
                step(*args)

            monkeypatch.setattr(memory, "_next", remember)
            parts, _ = await drive(dsl, memory=memory)
            assert parts[-1].ended, (place, committed, first.error)
            if before:
                assert before.items() <= snapshots[0].items(), (place, committed)
                checked += 1
            # Three replies are needed. One crash costs at most one of them.
            assert len(control.asked) <= 4
            # A call runs again only if its result was not saved.
            repeated = Counter(json.dumps(one) for one in control.called)
            assert all(count == 1 for count in repeated.values()) or not committed, (place, committed)
            assert len(control.called) - len(called) >= 4 - len(called) and asked <= len(control.asked) and len(kept) <= 4
    assert checked > 8


async def test_the_opening_is_what_the_first_model_call_saw(monkeypatch: pytest.MonkeyPatch) -> None:
    """The prompt holds the time. A second process must not build another one."""
    clock = iter(range(100))

    async def tick(self: Agent, prompt: str) -> str:
        return f"{prompt} at {next(clock)}"

    monkeypatch.setattr(Agent, "_with_tool_context", tick)
    control = Controlled(steady)
    controlled_agent(monkeypatch, control)
    probe = Memory()
    await drive(agent_dsl(), memory=probe)
    place = next(number for number, (kind, _, _) in enumerate(probe.log, 1) if kind == "call")
    control.asked.clear()
    await drive(agent_dsl(), memory=Memory((place, True)))
    assert next(clock) == 3 and len(control.asked) == 3
    assert {json.dumps(messages[:2]) for messages in control.asked} == {json.dumps(control.asked[0][:2])}


async def test_a_model_that_fails_after_the_tool_is_not_a_reason_to_repeat_it(monkeypatch: pytest.MonkeyPatch) -> None:
    control = Controlled(lambda number, messages: tool_calls(("look", {})) if number == 1 else 503)
    controlled_agent(monkeypatch, control, max_retries=1)
    turn = await run(agent_dsl(), Memory().progress(), query="run")
    assert (len(control.asked), len(control.called)) == (3, 1)
    assert not turn.ended and "**ERROR**" in str(turn.canvas.get_component_obj(AGENT).error())


@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param(ToolError("wrong field", code="invalid"), id="refused-by-tool"),
        pytest.param(RuntimeError("private detail"), id="broken"),
        pytest.param(UnknownToolOutcome("no reply in time"), id="unknown"),
        pytest.param("plain \x00 text", id="text"),
    ],
)
async def test_a_replayed_result_is_the_same_result(monkeypatch: pytest.MonkeyPatch, outcome: Any) -> None:
    def answering(name: str, args: dict[str, Any]) -> str:
        if isinstance(outcome, Exception):
            raise outcome
        return str(outcome) if not isinstance(outcome, UnknownToolOutcome) else outcome

    def insisting(number: int, messages: list[Message]) -> Message:
        """The model repeats the very same call. After an unknown outcome that ends the node."""
        at = rounds(messages)
        return tool_calls(("look", {"n": 1}), number=at) if at < 2 else says("done")

    seen = []
    for lose in (None, "call"):
        control, probe = Controlled(insisting, answering), Memory()
        controlled_agent(monkeypatch, control)
        if lose:
            await run(agent_dsl(), probe.progress(), query="run")
            probe = Memory((next(number for number, (kind, _, _) in enumerate(probe.log, 1) if kind == lose), True))
            control.asked.clear()
            control.called.clear()
            await run(agent_dsl(), probe.progress(), query="run")
        turn = await run(agent_dsl(), probe.progress(), query="run")
        seen.append((control.asked, control.called, turn.ended, str(turn.canvas.get_component_obj(AGENT).error()), turn.canvas.get_component_obj(AGENT).output("content")))
    assert seen[0] == seen[1]
    uncertain = not isinstance(outcome, ToolError) and (isinstance(outcome, (Exception, UnknownToolOutcome)))
    assert len(seen[0][1]) == (1 if uncertain else 2) and seen[0][2] is not uncertain
    assert "private detail" not in json.dumps(seen[0][0])


async def test_a_call_that_can_never_start_holds_the_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = {0: tool_calls(("look", {"n": 1}), ("missing", {}), number=0), 1: tool_calls(("look", "[]"), ("find", {}), number=1), 2: tool_calls(("look", {"n": 2}), number=2)}
    asked = []
    for lose in (None, 4, 5):
        control = Controlled(lambda number, messages: replies.get(rounds(messages)) or says("done"))
        controlled_agent(monkeypatch, control)
        parts, memory = await drive(agent_dsl(), memory=Memory((lose, True) if lose else None))
        assert parts[-1].ended and control.called == [("mcp-a", "look", {"n": 2})]
        assert [node for kind, _, node in memory.log if kind == "call"] == [AGENT]
        asked.append(control.asked[-1])
    assert asked[0] == asked[1] == asked[2]
    texts = [message["content"] for message in asked[0] if message["role"] == "tool"]
    assert len(texts) == 5 and "nothing in it was started" in texts[0] and "missing does not exist" in texts[1]


async def test_agents_of_one_batch_keep_their_own_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    other = "Agent:other"
    dsl = agent_dsl()
    nodes = dsl["components"]
    nodes[other] = {"obj": {"component_name": "Agent", "params": agent_params({"mcp-b": ("look",)}, sys_prompt="other system")}, "upstream": ["begin"], "downstream": [END]}
    nodes["begin"]["downstream"].append(other)
    nodes[END]["upstream"].append(other)
    nodes[END]["obj"]["params"]["content"] = [f"{{{AGENT}@content}} and {{{other}@content}}"]

    def reply(number: int, messages: list[Message]) -> Message:
        name = "b" if "other" in messages[0]["content"] else "a"
        return tool_calls(("look", {"of": name}), number=rounds(messages)) if rounds(messages) < 2 else says(name)

    control, probe = Controlled(reply), Memory()
    controlled_agent(monkeypatch, control)
    turns, _ = await drive(dsl, memory=probe)
    assert answer(turns) == "a and b"
    for place in range(1, probe.writes + 1):
        control.asked.clear()
        control.called.clear()
        parts, _ = await drive(dsl, memory=Memory((place, True)))
        assert answer(parts) == "a and b", place
        assert {(server, args["of"]) for server, _, args in control.called} == {("mcp-a", "a"), ("mcp-b", "b")}
        # Both nodes save what they can, so the crash of one costs the other nothing it had saved.
        assert len(control.called) == 4 and len(control.asked) <= 8, place


async def _halfway(monkeypatch: pytest.MonkeyPatch, control: Controlled) -> Memory:
    """The first reply is saved, and none of its results."""
    controlled_agent(monkeypatch, control)
    probe = Memory()
    await run(agent_dsl(), probe.progress(), query="run")
    memory = Memory((next(number for number, (kind, _, _) in enumerate(probe.log, 1) if kind == "turn"), True))
    await run(agent_dsl(), memory.progress(), query="run")
    assert memory.turns[AGENT].keys() == {0}
    control.asked.clear()
    control.called.clear()
    return memory


@pytest.mark.parametrize("damage", ["cut", "node", "turn", "opening", "result", "foreign", "alias"])
async def test_a_damaged_turn_starts_nothing(monkeypatch: pytest.MonkeyPatch, damage: str) -> None:
    control = Controlled(steady)
    memory = await _halfway(monkeypatch, control)
    turn = memory.turns[AGENT][0]
    content = json.loads(turn.document)
    if damage == "cut":
        turn.document = turn.document[:-9]
    elif damage == "result":
        turn.results[0] = turn.document
    elif damage == "foreign":
        memory.turns = {"Agent:gone": memory.turns[AGENT]}
    elif damage == "alias":
        turn.tools[0] = "mcp-b/look"
    else:
        turn.document = json.dumps(content | {damage: [] if damage == "opening" else "other"})
    stopped = await run(agent_dsl(), memory.progress(), query="run")
    assert isinstance(stopped.error, ProgressUnreadable) and control.asked == []
    # A changed alias holds only its own call. The rest of the batch is unchanged and only reads.
    assert [name for _, name, _ in control.called] == (["find"] if damage == "alias" else [])


async def test_what_cannot_be_recorded_does_not_begin(monkeypatch: pytest.MonkeyPatch) -> None:
    control = Controlled(steady)
    controlled_agent(monkeypatch, control)
    with monkeypatch.context() as patch:
        patch.setattr(chat.Base, "keeps_tool_call_text", False)
        turn = await run(agent_dsl(), Memory().progress(), query="run")
        assert isinstance(turn.error, ModelUnsupported) and turn.error.code == "model_not_supported"
    monkeypatch.setattr(Agent, "_load_tool_obj", lambda self, cpn: SimpleNamespace(get_meta=lambda: {"type": "function", "function": {"name": "inner", "parameters": {}}}))
    inner = {"component_name": "Inner", "name": "inner", "params": {}}
    turn = await run(_with_inner(inner), Memory().progress(), query="run")
    assert type(turn.error) is ProgressUnsavable and turn.error.code == "value_not_supported"
    assert control.asked == [] and control.called == []


def _with_inner(tool: dict[str, Any]) -> dict[str, Any]:
    dsl = agent_dsl()
    dsl["components"][AGENT]["obj"]["params"]["tools"] = [tool]
    return dsl


def test_only_the_plain_sdk_path_shows_broken_calls() -> None:
    plain = chat.Base("controlled", "test-model", "https://controlled.invalid/v1")
    bundled = chat.LiteLLMBase("controlled", "test-model", "https://controlled.invalid/v1", provider="OpenAI")
    assert plain.keeps_tool_call_text and not getattr(bundled, "keeps_tool_call_text", False)


def test_private_parts_stay_out_of_a_report() -> None:
    secret = "synthetic-secret"
    shown = repr(CallResult("text", secret)) + repr(ToolTarget("mcp-a", "look", secret))
    assert secret not in shown and ToolTarget("mcp-a", "look", secret).name == "mcp-a/look"
