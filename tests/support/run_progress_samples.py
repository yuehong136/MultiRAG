"""Record steps that a later version of the same engine must still be able to continue.

python -m tests.support.run_progress_samples

Each sample is a graph, the text saved in the middle of it and what continuing
gives. Recording refuses to replace a file, because old samples are the point.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from agent.component.base import ComponentBase
from agent.journal import ENGINE, SavedTurn
from agent.progress import finished_answer
from tests.support.agent_turns import Controlled, agent_dsl, controlled_agent
from tests.support.run_outside import planned, question
from tests.support.run_progress import Answers, Memory, drive, run, state, story

SAMPLES = Path(__file__).parents[1] / "fixtures" / "agent_progress" / f"engine-{ENGINE}.json"


@contextmanager
def invoked() -> Iterator[list[str]]:
    calls: list[str] = []
    sync, native = ComponentBase.invoke, ComponentBase.invoke_async

    def invoke(self: ComponentBase, **kwargs: Any) -> Any:
        calls.append(self._id)
        return sync(self, **kwargs)

    async def invoke_async(self: ComponentBase, **kwargs: Any) -> Any:
        calls.append(self._id)
        return await native(self, **kwargs)

    with patch.object(ComponentBase, "invoke", invoke), patch.object(ComponentBase, "invoke_async", invoke_async):
        yield calls


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


@contextmanager
def _provider(query: str) -> Iterator[Controlled]:
    """A model whose replies follow from the question. It asks for something else when it is asked again."""
    control = Controlled(planned)
    with pytest.MonkeyPatch.context() as patch:
        if query != "run":
            controlled_agent(patch, control)
        yield control


async def continued(sample: dict[str, Any]) -> dict[str, Any]:
    """Which nodes still run, what they ask for, and what the rest of the turn leaves behind."""
    saved = {
        node: {int(number): SavedTurn(turn["document"], *({int(slot): text for slot, text in turn[part].items()} for part in ("tools", "results"))) for number, turn in turns.items()}
        for node, turns in sample["turns"].items()
    }
    memory = Memory(step=sample["step"], document=sample["document"], results=dict(sample["results"]), turns=saved, answers=sample["answers"])
    with invoked() as calls, _provider(sample["query"]) as control:
        turns, memory = await drive(sample["dsl"], sample["replies"], memory=memory, query=sample["query"])
    left = {"steps": memory.step, "answer": finished_answer(memory.document), "state": _digest(state(turns[-1].canvas)), "events": _digest(story(turns))}
    return {"nodes": sorted(calls), "asked": len(control.asked), "called": sorted(json.dumps(call) for call in control.called)} | left


async def _interrupted(dsl: dict[str, Any], replies: list[Answers], place: int, query: str) -> Memory:
    """Lose the process right after this write has been committed."""
    memory, waiting = Memory((place, True)), iter(replies)
    while True:
        await run(dsl, memory.progress(), query=query)
        if memory.writes >= place:
            return memory
        memory.answers, memory.forms = next(waiting), None


async def _record() -> list[dict[str, Any]]:
    from tests.unit.test_run_progress import _PAUSED, _STRAIGHT

    samples = []
    plan = question([("look", {"n": "$ask"}), ("find", {"n": "$ask"})], [("look", {"n": "$ask"})])
    graphs = {key: (dsl, []) for key, dsl in _STRAIGHT.items()} | {key: (dsl, replies) for key, (dsl, replies, _) in _PAUSED.items()} | {"agent": (agent_dsl(), [])}
    for name, (dsl, replies) in graphs.items():
        query = plan if name == "agent" else "run"
        with _provider(query):
            _, whole = await drive(dsl, replies, query=query)
        # Behind the last result of a batch that is not finished yet, where a changed batch hurts most.
        results = [index for index, entry in enumerate(whole.log, 1) if entry[0] == "result"]
        places = [index for index in results if index + 1 in results] or results
        chosen = {places[len(places) // 2], places[-1]} | {index for index, entry in enumerate(whole.log, 1) if entry[0] in {"turn", "call"}}
        for place in sorted(chosen):
            with _provider(query):
                memory = await _interrupted(dsl, replies, place, query)
            sample = {
                "name": f"{name}-{place}",
                "dsl": dsl,
                "query": query,
                "step": memory.step,
                "document": memory.document,
                "results": memory.results,
                "turns": {node: {number: asdict(turn) for number, turn in turns.items()} for node, turns in memory.turns.items()},
                "answers": memory.answers,
                "replies": replies[len(memory.applied) + (memory.answers is not None) :],
            }
            samples.append(sample | {"expected": await continued(sample)})
    return samples


if __name__ == "__main__":
    if SAMPLES.exists():
        raise SystemExit(f"{SAMPLES.name} already exists. A changed result needs a new ENGINE.")
    SAMPLES.parent.mkdir(exist_ok=True)
    # One sample per line keeps a later addition reviewable.
    lines = ",\n".join(json.dumps(sample, separators=(",", ":")) for sample in asyncio.run(_record()))
    SAMPLES.write_text(f"[\n{lines}\n]\n", encoding="utf-8", newline="\n")
