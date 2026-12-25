"""Stop a run at every write, rebuild it from text and compare it with one that never stopped."""

import json
import random
from collections import Counter
from collections.abc import Iterator
from copy import deepcopy
from itertools import count as numbers
from typing import Any

import pytest

from agent.canvas import Canvas, Graph
from agent.component.base import ComponentBase
from agent.component.variable_assigner import VariableAssigner
from agent.journal import ENGINE, ProgressError, ProgressUnreadable, ProgressUnsavable
from agent.progress import TurnProgress, finished_answer
from common.exceptions import TaskCanceledException
from core.utils.redis_conn import REDIS_CONN
from tests.support.canvas_path_reset import dag_dsl, nested_assignment_dsl, paused_loop_dsl
from tests.support.canvas_routes import ANSWER, FORM, ITEM, JOIN, LOOP, A, B, C, X, parallel_loop_dsl, route_dsl
from tests.support.run_progress import GRAPH, Answers, Memory, answer, drive, plain, run, said, state, story
from tests.support.run_progress_samples import SAMPLES, continued

Op = dict[str, Any]


@pytest.fixture(autouse=True)
def calls(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> Iterator[list[str]]:
    monkeypatch.setattr(Graph, "is_canceled", lambda self: False)
    monkeypatch.setattr(REDIS_CONN, "delete", lambda *args: None)
    invoked: list[str] = []
    sync, native = ComponentBase.invoke, ComponentBase.invoke_async

    def invoke(self: ComponentBase, **kwargs: Any) -> Any:
        invoked.append(self._id)
        return sync(self, **kwargs)

    async def invoke_async(self: ComponentBase, **kwargs: Any) -> Any:
        invoked.append(self._id)
        return await native(self, **kwargs)

    monkeypatch.setattr(ComponentBase, "invoke", invoke)
    monkeypatch.setattr(ComponentBase, "invoke_async", invoke_async)
    with caplog.at_level("CRITICAL"):
        yield invoked


def op(target: str, operator: str, parameter: Any = None) -> Op:
    return {"variable": target, "operator": operator, "parameter": parameter}


def assign(dsl: dict[str, Any], node: str, *operations: Op) -> None:
    dsl["components"][node]["obj"]["params"]["variables"] = list(operations)


def variables(dsl: dict[str, Any], **values: Any) -> None:
    kinds = {dict: "object", list: "array", str: "string"}
    for name, value in values.items():
        dsl["variables"][name] = {"type": kinds.get(type(value), "number"), "value": value}
        dsl["globals"]["env." + name] = deepcopy(value)


def shared() -> dict[str, Any]:
    """y names the list that x grows. Values and key order that JSONB would change."""
    dsl = dag_dsl({"begin": [A], A: [B, X], B: [C], X: [C], C: [ANSWER], ANSWER: []})
    variables(dsl, x=[1], y=[], obj={"zz": 1e22, "a": 1.0, "m": [True, 1, 0.1, None, "\x00\ud800"]}, five=5)
    assign(dsl, A, op("env.y", "overwrite", "env.x"), op("begin@copy", "overwrite", "env.obj"))
    assign(dsl, B, op("env.x", "append", "env.five"))
    assign(dsl, X, op("begin@copy.deep.er", "overwrite", "env.five"))
    assign(dsl, C, op("env.x", "append", "env.five"))
    dsl["components"][ANSWER]["obj"]["params"]["content"] = ["{env.x}/{env.y}/{begin@copy}"]
    return dsl


def configured_list() -> dict[str, Any]:
    """Each round of the outer loop assigns the very list of the inner loop's configuration."""
    outer, step, inner, marker = "Loop:outer", "LoopItem:outer", LOOP, ITEM
    dsl = dag_dsl({"begin": [outer], outer: [ANSWER], step: [inner], inner: [], marker: [A], A: [B], B: [], ANSWER: []})
    nodes = dsl["components"]
    for child, parent in ((step, outer), (inner, outer), (marker, inner), (A, inner), (B, inner)):
        nodes[child]["parent_id"] = parent
    nodes[outer]["obj"]["params"]["maximum_loop_count"] = 2
    nodes[inner]["obj"]["params"].update(maximum_loop_count=1, loop_variables=[{"variable": "arr", "input_mode": "constant", "type": "array<number>", "value": []}])
    variables(dsl, y=[], one=1)
    assign(dsl, A, op(f"{inner}@arr", "append", "env.one"))
    assign(dsl, B, op("env.y", "overwrite", f"{inner}@arr"))
    nodes[ANSWER]["obj"]["params"]["content"] = ["{env.y}"]
    return dsl


def nested_iteration() -> dict[str, Any]:
    dsl = route_dsl("iteration")
    dsl["components"][LOOP]["obj"]["params"]["outputs"] = {"seen": {"type": "array", "ref": ITEM + "@item", "value": []}, "joined": {"type": "array", "ref": JOIN + "@none", "value": []}}
    variables(dsl, items=[{"n": 1}, {"n": 2}, [3]])
    dsl["components"][ANSWER]["obj"]["params"]["content"] = ["{" + LOOP + "@seen}/{env.items}/{env.join}"]
    return dsl


def switch_message() -> dict[str, Any]:
    dsl = route_dsl("wide")
    dsl["components"][ANSWER]["obj"]["params"]["content"] = ["one {env.join}", "two {env.a}", "three {sys.query}"]
    return dsl


def chorus() -> dict[str, Any]:
    """Two messages of one batch, one in every round of a loop, and one at the end."""
    left, right, step, inner = "Message:left", "Message:right", "LoopItem:step", "Message:round"
    dsl = dag_dsl({"begin": [left, right], left: [LOOP], right: [LOOP], LOOP: [ANSWER], step: [A], A: [inner], inner: [], ANSWER: []})
    nodes = dsl["components"]
    for child in (step, A, inner):
        nodes[child]["parent_id"] = LOOP
    nodes[LOOP]["obj"]["params"]["maximum_loop_count"] = 3
    variables(dsl, n=0, one=1)
    assign(dsl, A, op("env.n", "+=", 1))
    for node, text in {left: "<think>left", right: "right\n", inner: "[{env.n}]", ANSWER: "end {env.n}"}.items():
        nodes[node]["obj"]["params"]["content"] = [text]
    return dsl


_STRAIGHT = {
    **{f"{case}{'-reverse' * flip}": route_dsl(case, flip) for case in ("deep", "wide", "late", "exception", "success", "loop", "iteration", "exit") for flip in (False, True)},
    "shared": shared(),
    "configured-list": configured_list(),
    "nested-iteration": nested_iteration(),
    "chorus": chorus(),
}
_YES = {FORM: {"confirm": "yes"}}


def two_forms() -> dict[str, Any]:
    """Both forms ask for a field of the same name."""
    second = "UserFillUp:second"
    dsl = route_dsl("pause")
    spec = dsl["components"]
    spec[A]["downstream"] = [second]
    spec[second] = deepcopy(spec[FORM])
    spec[second].update(upstream=[A], downstream=[JOIN])
    spec[ANSWER]["obj"]["params"]["content"] = ["{UserFillUp:confirm@confirm}/{UserFillUp:second@confirm}/{env.join}"]
    return dsl


_PAUSED: dict[str, tuple[dict[str, Any], list[Answers], str]] = {
    "same-names": (two_forms(), [{FORM: {"confirm": "left"}, "UserFillUp:second": {"confirm": "right"}}], "left/right/1"),
    "form-loop": (paused_loop_dsl(), [{"UserFillUp:answer": {"answer": text}} for text in ("first", "second")], "Result: second"),
    "loop-route": (route_dsl("pause-loop"), [_YES, _YES], "visited=2"),
    "iteration-route": (route_dsl("pause-iteration"), [_YES, _YES], "visited=2"),
    **{f"beside-{name}{'-reverse' * flip}": (parallel_loop_dsl(name == "iteration", flip), [_YES], "total=2/1") for name in ("loop", "iteration") for flip in (False, True)},
}


@pytest.mark.parametrize("name", _STRAIGHT)
async def test_uninterrupted_run_equals_the_existing_one(calls: list[str], name: str) -> None:
    expected = await run(_STRAIGHT[name], query="run")
    before = Counter(calls)
    calls.clear()
    turns, memory = await drive(_STRAIGHT[name])
    assert len(turns) == 1 and turns[0].ended and expected.ended
    assert state(turns[0].canvas) == state(expected.canvas)
    assert Counter(calls) == before
    assert [plain(event) for _, event in turns[0].events] == [plain(event) for _, event in expected.events]
    assert Counter(kind for kind, _, _ in memory.log) == {"boundary": memory.step, "result": len(calls)}
    # JSONB cannot hold half a character, and nothing could display it either.
    assert finished_answer(memory.document) == said(event for _, event in expected.events).replace("\ud800", "\ufffd")
    if name == "chorus":
        assert finished_answer(memory.document) == "<think>leftright\n[1][2][3]end 3"


@pytest.mark.parametrize("name", [*_STRAIGHT, *_PAUSED])
async def test_losing_any_write_changes_nothing(calls: list[str], name: str) -> None:
    dsl, replies, text = _PAUSED[name] if name in _PAUSED else (_STRAIGHT[name], [], None)
    turns, whole = await drive(dsl, replies)
    expected, events, count = state(turns[-1].canvas), story(turns), Counter(calls)
    spoken = finished_answer(whole.document)
    assert spoken == answer(turns).replace("\ud800", "\ufffd") and spoken
    assert turns[-1].ended and len(turns) == len(replies) + 1 and whole.applied == replies
    if text is not None:
        assert turns[-1].canvas.history[-1][1]["content"] == text
    for number in range(1, whole.writes + 1):
        for committed in (False, True):
            calls.clear()
            turns, memory = await drive(dsl, replies, memory=Memory((number, committed)))
            assert state(turns[-1].canvas) == expected, (number, committed)
            assert story(turns) == events, (number, committed)
            assert finished_answer(memory.document) == spoken, (number, committed)
            # Only a node whose own result was lost runs again.
            again = Counter(node for kind, _, node in memory.log if kind == "lost" and node)
            assert Counter(calls) == count + again, (number, committed)
            assert memory.applied == replies


@pytest.mark.parametrize("name", ["wide", "iteration", "shared", "same-names", "beside-iteration"])
async def test_leaving_at_any_event_changes_nothing(name: str) -> None:
    dsl, replies, _ = _PAUSED[name] if name in _PAUSED else (_STRAIGHT[name], [], None)
    turns, _ = await drive(dsl, replies)
    expected, events = state(turns[-1].canvas), story(turns)
    for stop in range(1, len(turns[0].events) + 1):
        turns, memory = await drive(dsl, replies, stop_after=stop)
        assert state(turns[-1].canvas) == expected, stop
        assert story(turns) == events and memory.applied == replies


@pytest.mark.parametrize("flip", [False, True])
@pytest.mark.parametrize("peer", ["VariableAssigner", "Message", "Loop", "Iteration"])
async def test_only_the_failed_sibling_runs_again(calls: list[str], monkeypatch: pytest.MonkeyPatch, peer: str, flip: bool) -> None:
    good, bad = f"{peer}:good", "VariableAssigner:bad"
    edges = {"begin": [bad, good] if flip else [good, bad], good: [JOIN], bad: [JOIN], JOIN: [ANSWER], ANSWER: []}
    if peer in {"Loop", "Iteration"}:
        edges[f"{peer}Item:step"] = []
    dsl = dag_dsl(edges)
    if peer in {"Loop", "Iteration"}:
        dsl["components"][f"{peer}Item:step"]["parent_id"] = good
        dsl["components"][good]["obj"]["params"].update({"maximum_loop_count": 1} if peer == "Loop" else {"items_ref": "env.items"})
        variables(dsl, items=[4])
    dsl["components"][ANSWER]["obj"]["params"]["content"] = ["{env.join}{env.bad}" + ("{env.good}" if peer == "VariableAssigner" else "")]
    expected = state((await run(dsl, query="run")).canvas)
    calls.clear()
    failing = [True]
    original = VariableAssigner._invoke

    def fail(self: VariableAssigner, **kwargs: Any) -> None:
        if self._id == bad and failing:
            raise RuntimeError("temporary")
        original(self, **kwargs)

    monkeypatch.setattr(VariableAssigner, "_invoke", fail)
    memory = Memory()
    for _ in range(3):
        turn = await run(dsl, memory.progress(), query="run")
        assert turn.canvas.error == "temporary" and not turn.ended and good in memory.results and bad not in memory.results
    failing.clear()
    turns, memory = await drive(dsl, memory=memory)
    assert state(turns[-1].canvas) == expected
    assert Counter(calls)[good] == 1 and Counter(calls)[bad] == 4 and Counter(calls)["begin"] == 1


@pytest.mark.parametrize("name", ["chorus", "wide", "iteration", "same-names", "beside-loop"])
async def test_a_stop_saves_nothing_more_and_loses_nothing(calls: list[str], monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    dsl, replies, _ = _PAUSED[name] if name in _PAUSED else (_STRAIGHT[name], [], None)
    turns, whole = await drive(dsl, replies)
    expected, events, spoken = state(turns[-1].canvas), story(turns), finished_answer(whole.document)
    monkeypatch.setattr("agent.canvas.has_canceled", lambda task: pytest.fail("The cache was asked"))
    for limit in numbers(1):
        asked, saved = [0], [0]

        def stopped(asked: list[int] = asked, saved: list[int] = saved, limit: int = limit) -> bool:
            asked[0] += 1
            if asked[0] == limit:
                saved[0] = memory.writes
            return asked[0] >= limit

        memory = Memory(stopped=stopped)
        turn = await run(dsl, memory.progress(), query="run")
        if asked[0] < limit:
            assert limit > 10 and (turn.ended or memory.forms is not None)
            break
        # From the first yes on, not one more write. The first form can come before the last question.
        assert memory.writes == saved[0], limit
        memory.stopped = lambda: False
        if memory.forms is not None:
            memory.answers, memory.forms = replies[0], None
        elif not turn.ended:
            assert isinstance(turn.error, (ProgressError, TaskCanceledException)) and not isinstance(turn.error, (ProgressUnreadable, ProgressUnsavable))
        later, memory = await drive(dsl, replies[1:] if memory.answers else replies, memory=memory)
        assert state(later[-1].canvas) == expected and finished_answer(memory.document) == spoken, limit
        assert story([turn, *later]) == events, limit


@pytest.mark.parametrize("name", ["chorus", "wide", "iteration", "same-names", "beside-loop"])
async def test_leaving_ends_at_a_saved_step_and_repeats_no_node(calls: list[str], name: str) -> None:
    dsl, replies, _ = _PAUSED[name] if name in _PAUSED else (_STRAIGHT[name], [], None)
    turns, whole = await drive(dsl, replies)
    expected, events, count, spoken = state(turns[-1].canvas), story(turns), Counter(calls), finished_answer(whole.document)
    calls.clear()
    turns, memory = await drive(dsl, replies, memory=Memory(leaving=lambda: True))
    # Every process saves exactly one more step, and the first one also the start.
    assert len(turns) >= whole.step - 1 and memory.step == whole.step
    assert state(turns[-1].canvas) == expected and story(turns) == events and finished_answer(memory.document) == spoken
    assert Counter(calls) == count


def test_only_a_finished_step_has_an_answer() -> None:
    def text(**change: Any) -> str:
        return json.dumps({"v": ENGINE, "pending": [], "last": ANSWER, "answer": "a\0b\ud800c\U0001f600"} | change)

    assert finished_answer(text()) == "a\ufffdb\ufffdc\U0001f600"
    for document in (None, "", "[]", "{}", text(v=ENGINE + 1), text(pending=[ANSWER]), text(last=None)):
        with pytest.raises(ProgressUnreadable):
            finished_answer(document)


async def test_saved_samples_of_this_engine_still_continue() -> None:
    """A step saved by an earlier commit must continue as that commit would have continued it.

    If this fails, the change is a new engine: raise ``ENGINE`` and record new
    samples with tests/support/run_progress_samples.py. Never edit old ones.
    """
    samples = json.loads(SAMPLES.read_text(encoding="utf-8"))
    assert len(samples) >= 20
    for sample in samples:
        assert await continued(sample) == sample["expected"], sample["name"]


async def test_a_handled_error_is_a_result(calls: list[str]) -> None:
    dsl = route_dsl("exception")
    _, whole = await drive(dsl)
    place = next(index for index, entry in enumerate(whole.log, 1) if entry[0] == "result" and entry[2] == B)
    calls.clear()
    turns, _ = await drive(dsl, memory=Memory((place, True)))
    assert turns[-1].ended and Counter(calls)[B] == 1


async def test_a_picked_template_stays_picked(monkeypatch: pytest.MonkeyPatch) -> None:
    dsl = switch_message()
    picks = iter([dsl["components"][ANSWER]["obj"]["params"]["content"][1]])
    monkeypatch.setattr("agent.component.message.random.choice", lambda options: next(picks))
    turns, memory = await drive(dsl, memory=Memory((12, True)))
    assert ("result", memory.step - 1, ANSWER) in memory.log and len(turns) == 2
    assert turns[-1].canvas.history[-1] == ("assistant", turns[-1].canvas.history[-1][1])
    assert turns[-1].canvas.history[-1][1]["content"] == "two 1"


@pytest.mark.parametrize(
    "change", ["none", "empty", "shared", "append", "extend", "drop-head", "drop-tail", "index", "json", "remove-first", "remove-last", "list", "clear", "overwrite", "set", "increment"]
)
async def test_nested_assignments_survive_every_stop(change: str) -> None:
    dsl = nested_assignment_dsl(change)
    expected = await run(dsl, query="run")
    _, whole = await drive(dsl)
    for number in range(1, whole.writes + 1):
        turns, _ = await drive(dsl, memory=Memory((number, True)))
        assert state(turns[-1].canvas) == state(expected.canvas) and type(turns[-1].error) is type(expected.error)


def _random_assignments(seed: int) -> dict[str, Any]:
    """Single nodes alias anything. Parallel ones mostly keep to their own variables."""
    pick = random.Random(seed)
    layers = [1, 2, *(pick.randint(1, 2) for _ in range(pick.randint(1, 3)))]
    edges: dict[str, list[str]] = {"begin": []}
    above = ["begin"]
    operations: dict[str, list[Op]] = {}
    for depth, width in enumerate(layers):
        layer = [f"VariableAssigner:n{depth}{side}" for side in "ab"[:width]]
        for parent in above:
            edges[parent] = list(layer)
        for node in layer:
            edges[node] = []
            side = node[-1] if width == 2 and pick.random() < 0.9 else "ab"
            lists = [name for name in ("env.a1", "env.a2", "env.b1", "env.b2", "begin@a", "begin@b") if name[4] in side or name.partition("@")[2] in tuple(side)]
            objects = [name for name in ("begin@oa", "begin@pa", "begin@ob", "begin@pb") if name[-1] in side]
            # Only component outputs have addressable fields.
            operations[node] = [op(f"begin@{name}", "overwrite", f"env.{name}") for name in ("oa", "pa", "ob", "pb")] if not depth else []
            for _ in range(pick.randint(1, 4)):
                kind = pick.random()
                target, source = pick.choice(lists), pick.choice(lists)
                if kind < 0.35:
                    operations[node].append(op(target, "append", pick.choice(["env.n", "env.m"])))
                elif kind < 0.6:
                    operations[node].append(op(target, "overwrite", source))
                elif kind < 0.7:
                    operations[node].append(op(pick.choice(objects), "overwrite", pick.choice(objects)))
                elif kind < 0.95:
                    operations[node].append(op(f"{pick.choice(objects)}.{pick.choice('klx')}", "overwrite", pick.choice(["env.n", "env.m", *lists])))
                else:
                    operations[node].append(op(target, "remove_first"))
        above = layer
    dsl = dag_dsl(edges)
    variables(dsl, a1=[1], a2=[2000, 3000], b1=[], b2=[1.5], oa={"k": 1, "l": [1]}, pa={}, ob={"l": 1e22}, pb={"x": []}, n=1000, m=1.5)
    for node, items in operations.items():
        assign(dsl, node, *items)
    return dsl


@pytest.mark.parametrize("block", range(4))
async def test_random_assignments_survive_random_stops(block: int) -> None:
    ended: Counter[bool] = Counter()
    for seed in range(block * 25, block * 25 + 25):
        dsl = _random_assignments(seed)
        expected = await run(dsl, query="run")
        ended[expected.ended] += 1
        _, whole = await drive(dsl)
        for number in random.Random(seed).sample(range(1, whole.writes + 1), min(6, whole.writes)):
            for committed in (False, True):
                turns, _ = await drive(dsl, memory=Memory((number, committed)))
                assert (state(turns[-1].canvas), str(turns[-1].error), turns[-1].canvas.error) == (state(expected.canvas), str(expected.error), expected.canvas.error), (seed, number, committed)
    assert ended[True] >= 12, ended


async def _stopped() -> Memory:
    """A batch of two whose second node has finished and whose first one has not."""
    _, whole = await drive(_STRAIGHT["shared"])
    batch = max(index for index, entry in enumerate(whole.log, 1) if entry[2] in {B, X})
    memory = Memory((batch + 1, False))
    turn = await run(_STRAIGHT["shared"], memory.progress(), query="run")
    assert isinstance(turn.error, ProgressError) and memory.results.keys() == {B, X}
    memory.results.pop(B)
    memory.lose = None
    return memory


_DOCUMENT: dict[str, Any] = {
    "newer-version": lambda saved: saved.update(v=ENGINE + 1),
    "older-version": lambda saved: saved.update(v=ENGINE - 1),
    "missing-answer": lambda saved: saved.pop("answer"),
    "boolean-version": lambda saved: saved.update(v=True),
    "other-graph": lambda saved: saved.update(graph="b" * 64),
    "other-step": lambda saved: saved.update(step=saved["step"] + 1),
    "missing-node": lambda saved: saved["nodes"].pop(C),
    "extra-node": lambda saved: saved["nodes"].update({"Message:new": {"inputs": {}, "outputs": {}}}),
    "unknown-pending": lambda saved: saved["pending"].append("Message:new"),
    "unknown-completed": lambda saved: saved["completed"].append("Message:new"),
    "unknown-last": lambda saved: saved.update(last="Message:new"),
    "nothing-left-of-nothing": lambda saved: saved.update(last=None, pending=[]),
    "changed-configuration": lambda saved: saved.update(settings=saved["settings"] + 1),
    "missing-object": lambda saved: saved["objects"].pop(),
    "negative-object": lambda saved: saved["state"].update(globals={"o": -1}),
    "unknown-tag": lambda saved: saved["state"].update(globals={"x": 0}),
    "missing-state": lambda saved: saved["state"].pop("history"),
    "finished-node-not-pending": lambda saved: saved.update(pending=[C]),
}
_RESULT: dict[str, Any] = {
    "newer-version": lambda saved: saved.update(v=ENGINE + 1),
    "other-graph": lambda saved: saved.update(graph="b" * 64),
    "other-step": lambda saved: saved.update(step=saved["step"] - 1),
    "other-node": lambda saved: saved.update(node=C),
    "other-values": lambda saved: saved["nodes"].update({C: next(iter(saved["nodes"].values()))}),
    "missing-object": lambda saved: saved.update(changed=[[10**6, []]]),
    "other-container": lambda saved: saved.update(changed=[[len(saved["objects"]), 7]]),
}


@pytest.mark.parametrize(("part", "damage"), [("document", name) for name in [*_DOCUMENT, "cut", "gone"]] + [("result", name) for name in [*_RESULT, "cut"]])
async def test_damaged_progress_stops_before_any_node(calls: list[str], part: str, damage: str) -> None:
    memory = await _stopped()
    text = memory.document if part == "document" else memory.results[X]
    assert text
    if damage == "cut":
        text = text[:-1]
    elif damage != "gone":
        saved = json.loads(text)
        (_DOCUMENT if part == "document" else _RESULT)[damage](saved)
        text = json.dumps(saved)
    if part == "document":
        memory.document = None if damage == "gone" else text
    else:
        memory.results[X] = text
    calls.clear()
    writes = memory.writes
    turn = await run(_STRAIGHT["shared"], memory.progress(), query="run")
    assert isinstance(turn.error, ProgressUnreadable) and not turn.ended
    # Not even the sibling that comes first in the batch may start.
    assert calls == [] and memory.writes == writes
    if part == "document":
        assert turn.events == []


async def test_changed_graph_cannot_continue_saved_progress(calls: list[str]) -> None:
    memory = await _stopped()
    calls.clear()
    graph = deepcopy(_STRAIGHT["shared"])
    graph["components"].pop(C)
    for node in (B, X):
        graph["components"][node]["downstream"] = [ANSWER]
    turn = await run(graph, memory.progress(), query="run")
    assert isinstance(turn.error, ProgressError) and calls == []


@pytest.mark.parametrize("value", ["1e999", "-1e999", "NaN"])
async def test_a_value_that_would_change_is_never_saved(calls: list[str], value: str) -> None:
    dsl = json.loads(json.dumps(_STRAIGHT["deep"]))
    dsl["globals"]["env.odd"] = [float(value)]
    memory = Memory()
    turn = await run(dsl, memory.progress(), query="run")
    assert isinstance(turn.error, ProgressError) and calls == [] and memory.log == []


async def test_oversized_progress_is_not_saved(calls: list[str]) -> None:
    dsl = json.loads(json.dumps(_STRAIGHT["deep"]))
    dsl["globals"]["env.odd"] = "x" * (4 * 1024 * 1024)
    memory = Memory()
    turn = await run(dsl, memory.progress(), query="run")
    assert isinstance(turn.error, ProgressError) and calls == [] and memory.log == []


async def test_finished_progress_only_repeats_the_end(calls: list[str]) -> None:
    turns, memory = await drive(_STRAIGHT["wide"])
    calls.clear()
    writes = memory.writes
    again = await run(_STRAIGHT["wide"], memory.progress(), query="run")
    assert [event["event"] for _, event in again.events] == ["workflow_finished"]
    assert calls == [] and memory.writes == writes and state(again.canvas) == state(turns[-1].canvas)
    assert plain(again.events[0][1]) == plain(turns[-1].events[-1][1])


async def test_a_later_step_needs_its_document() -> None:
    canvas = Canvas(json.dumps(_STRAIGHT["deep"]), tenant_id="progress-unit")
    for progress in (TurnProgress(Memory(), GRAPH, step=1), TurnProgress(Memory(), GRAPH, results={A: "{}"}), TurnProgress(Memory(), GRAPH, answers={})):
        if progress.answers == {}:
            assert progress.restore(canvas) is None
            continue
        with pytest.raises(ProgressError):
            progress.restore(canvas)
    canvas._thread_pool.shutdown(wait=True)
