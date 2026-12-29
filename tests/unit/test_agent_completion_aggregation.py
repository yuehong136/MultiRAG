"""Public aggregation must retain results and reject empty or opaque success payloads."""

from functools import partial
from typing import Any

import pytest

from api.utils.agent_completion import AgentCompletionAccumulator, normalize_agent_event


def test_complete_result_keeps_terminal_outputs_and_independent_trace() -> None:
    node = {"event": "node_finished", "data": {"component_id": "LLM:one", "outputs": {"structured": {"count": 2}}, "elapsed_time": 0.2}}
    events: list[dict[str, Any]] = [
        {"event": "message", "data": {"content": "Hello "}},
        node,
        {"event": "message", "data": {"content": "world", "reference": {"chunks": {"0": {"id": "chunk"}}}}},
        {"event": "message_end", "data": {"reference": {"doc_aggs": [{"id": "doc"}]}}},
        {"event": "workflow_finished", "data": {"outputs": {"result": "world"}}},
    ]
    aggregate = AgentCompletionAccumulator(return_trace=True)
    for event in events:
        aggregate.add(normalize_agent_event(event))
    node["data"]["outputs"]["structured"]["count"] = 99
    answer = aggregate.finish(require_terminal=True)
    assert answer["event"] == "workflow_finished" and answer["data"]["outputs"] == {"result": "world"}
    assert answer["data"]["content"] == "Hello world"
    assert answer["data"]["reference"] == {"chunks": {"0": {"id": "chunk"}}, "doc_aggs": [{"id": "doc"}]}
    assert answer["data"]["structured"] == {"LLM:one": {"count": 2}}
    assert answer["data"]["trace"][0]["trace"][0]["outputs"]["structured"] == {"count": 2}


@pytest.mark.parametrize(
    "events", [[], [{"event": "workflow_started", "data": {}}], [{"event": "message_end", "data": {}}], [{"event": "workflow_finished", "data": {"outputs": {"content": "", "_elapsed_time": 1}}}]]
)
def test_empty_workflow_cannot_be_reported_as_success(events: list[dict[str, Any]]) -> None:
    aggregate = AgentCompletionAccumulator()
    for event in events:
        aggregate.add(normalize_agent_event(event))
    with pytest.raises(ValueError):
        aggregate.finish(require_terminal=True)


def test_deferred_handles_are_not_strings_and_other_opaque_objects_fail() -> None:
    callback = partial(str, "deferred")
    event = normalize_agent_event({"event": "node_finished", "data": {"outputs": {"content": callback}}})
    assert event["data"]["outputs"]["content"] is None
    with pytest.raises(TypeError):
        normalize_agent_event({"event": "node_finished", "data": {"outputs": {"opaque": object()}}})


def test_null_structured_output_is_not_a_success_result() -> None:
    aggregate = AgentCompletionAccumulator()
    aggregate.add({"event": "node_finished", "data": {"component_id": "LLM:empty", "outputs": {"structured": None}}})
    aggregate.add({"event": "workflow_finished", "data": {"outputs": {"structured": None}}})
    with pytest.raises(ValueError, match="no output"):
        aggregate.finish(require_terminal=True)


def test_committed_pause_keeps_form_after_earlier_message_end_is_flushed() -> None:
    aggregate = AgentCompletionAccumulator()
    aggregate.add({"event": "message", "data": {"content": "Draft"}})
    aggregate.add({"event": "user_inputs", "data": {"inputs": {"approval": {"type": "line"}}, "tips": "Approve draft"}})
    aggregate.add({"event": "message_end", "data": {"reference": {"chunks": {"0": {"id": "draft-source"}}}}})
    answer = aggregate.finish(require_terminal=True)
    assert answer["event"] == "user_inputs"
    assert answer["data"]["inputs"] == {"approval": {"type": "line"}} and answer["data"]["tips"] == "Approve draft"
    assert answer["data"]["content"] == "Draft" and answer["data"]["reference"]["chunks"]["0"]["id"] == "draft-source"


def test_nontext_message_and_nonobject_data_are_rejected() -> None:
    with pytest.raises(ValueError):
        normalize_agent_event({"event": "message_end", "data": []})
    with pytest.raises(ValueError):
        AgentCompletionAccumulator().add({"event": "message", "data": {"content": []}})


def test_generated_files_survive_message_end_without_inline_data_or_shared_proof() -> None:
    aggregate = AgentCompletionAccumulator()
    for index in (1, 2):
        descriptor = {"doc_id": f"file-{index}", "filename": "same.txt", "mime_type": "text/plain", "size": index}
        raw = {**descriptor, "shared": True, "content": "inline body", "path": "private location"}
        frame = normalize_agent_event({"event": "message_end", "data": {"downloads": [raw, {"doc_id": descriptor["doc_id"], "filename": "duplicate"}, None, {"doc_id": ""}]}})
        assert frame["data"] == {"downloads": [descriptor]}
        assert raw["shared"] is True
        aggregate.add(frame)
    aggregate.add(normalize_agent_event({"event": "workflow_finished", "data": {"outputs": {}}}))
    answer = aggregate.finish(require_terminal=True)
    assert [item["doc_id"] for item in answer["data"]["downloads"]] == ["file-1", "file-2"]
    assert normalize_agent_event({"event": "message_end", "data": {}})["data"] == {}
    unrelated = AgentCompletionAccumulator()
    unrelated.add({"event": "workflow_finished", "data": {"outputs": {"content": "other answer"}}})
    assert "downloads" not in unrelated.finish()["data"]


@pytest.mark.parametrize("kind", ["node_started", "node_finished"])
def test_non_json_diagnostics_keep_the_node_identity_and_the_following_answer(kind: str) -> None:
    identity = {"component_id": "LLM:one", "component_name": "Answer", "component_type": "LLM"}
    envelope = {"event": kind, "message_id": "m", "task_id": "t", "session_id": "s", "run_id": "r", "created_at": 7}
    cyclic: dict[str, Any] = {}
    cyclic["self"] = cyclic
    for bad in (object(), float("nan"), float("inf"), cyclic):
        raw = {**envelope, "data": {**identity, "inputs": {"query": "private"}, "outputs": {"bad": bad}}, "debug": "private"}
        frame = normalize_agent_event(raw)
        assert frame == {**envelope, "data": identity}
        assert raw["data"]["outputs"]["bad"] is bad
        for key in ("code", "retcode"):
            with pytest.raises((TypeError, ValueError)):
                normalize_agent_event({**raw, key: 500})
        for missing in identity:
            with pytest.raises((TypeError, ValueError)):
                normalize_agent_event({**raw, "data": {**raw["data"], missing: None}})
        aggregate = AgentCompletionAccumulator()
        aggregate.add(frame)
        aggregate.add(normalize_agent_event({"event": "message", "data": {"content": "answer"}}))
        aggregate.add(normalize_agent_event({"event": "workflow_finished", "data": {}}))
        assert aggregate.finish(require_terminal=True)["data"]["content"] == "answer"
        for other in ("message", "workflow_finished", "error", "tool_result"):
            with pytest.raises((TypeError, ValueError)):
                normalize_agent_event({**raw, "event": other})
