"""Run admission accepts one complete answer for a static UserFillUp group."""

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from api.run_platform.commands import SubmitInteraction
from api.run_platform.forms import first_position, validate_answer, validate_position
from tests.support.canvas_path_reset import dag_dsl, paused_dsl, paused_loop_dsl

_FIRST, _SECOND = "UserFillUp:first", "UserFillUp:second"
_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "run_platform" / "v2" / "admission.json"


def _snapshot() -> dict[str, Any]:
    snapshot = dag_dsl({"begin": [_SECOND, _FIRST], _FIRST: ["Message:answer"], _SECOND: ["Message:answer"], "Message:answer": [], "VariableAssigner:draft": []})
    for node, key, kind in ((_FIRST, "approved", "boolean"), (_SECOND, "count", "number")):
        snapshot["components"][node]["obj"]["params"] = {
            "inputs": {"name": {"type": "line", "name": "private label", "options": [], "value": "private input"}, key: {"type": kind, "optional": False}},
            "tips": "private instructions",
            "outputs": {"answer": {"type": "string", "value": "private output"}},
        }
    return snapshot


def _answer() -> dict[str, dict[str, Any]]:
    return SubmitInteraction.model_validate(json.loads(_FIXTURE.read_text(encoding="utf-8"))["answer"]).response


def test_stored_form_group_retains_instance_keys_and_no_display_or_runtime_data() -> None:
    snapshot = _snapshot()
    before = deepcopy(snapshot)
    position = first_position(snapshot)
    assert position == (_SECOND, _FIRST)
    schema = validate_position(snapshot, position)
    assert schema == {
        _FIRST: {"name": {"type": "line", "optional": False}, "approved": {"type": "boolean", "optional": False}},
        _SECOND: {"name": {"type": "line", "optional": False}, "count": {"type": "number", "optional": False}},
    }
    assert snapshot == before
    snapshot["components"][_FIRST]["obj"]["params"]["inputs"].clear()
    answer = _answer()
    validate_answer(schema, answer)
    assert answer == _answer()
    assert answer[_FIRST]["name"] == "" and answer[_FIRST]["approved"] is False
    assert answer[_SECOND]["name"] == "n" and type(answer[_SECOND]["count"]) is int and answer[_SECOND]["count"] == 0


def test_later_positions_are_selected_by_the_host_only() -> None:
    snapshot = paused_loop_dsl()
    with pytest.raises(ValueError):
        first_position(snapshot)
    position = ("UserFillUp:answer",)
    first = validate_position(snapshot, position)
    validate_answer(first, {position[0]: {"answer": "first"}})
    second = validate_position(snapshot, position)
    assert first == second and first[position[0]] is not second[position[0]]
    with pytest.raises(ValueError):
        validate_answer(second, {position[0]: {}})
    validate_answer(second, {position[0]: {"answer": "second"}})


@pytest.mark.parametrize("ids", [(), (_FIRST, _FIRST), ("missing",), ("begin",), ("Message:answer",), (_SECOND, "VariableAssigner:draft")])
def test_position_requires_unique_real_forms(ids: tuple[str, ...]) -> None:
    with pytest.raises(ValueError):
        validate_position(_snapshot(), ids)


@pytest.mark.parametrize(
    ("node_id", "patch"),
    [
        ("begin", {"downstream": []}),
        ("begin", {"downstream": [_FIRST, _FIRST]}),
        ("begin", {"downstream": [_FIRST]}),
        ("begin", {"downstream": [_FIRST, _SECOND, "Message:answer"]}),
        ("begin", {"downstream": [_FIRST, "missing"]}),
        ("begin", {"upstream": ["Message:answer"]}),
        ("begin", {"obj": {"component_name": "Begin", "params": {"mode": "Webhook"}}}),
        ("begin", {"obj": {"component_name": "Begin", "params": {"inputs": {"x": {"type": "file"}}}}}),
        ("begin", {"obj": {"component_name": "Begin", "params": {"inputs": []}}}),
        (_FIRST, {"parent_id": "Loop:1"}),
        (_FIRST, {"upstream": []}),
        (_FIRST, {"upstream": ["begin", _SECOND]}),
        (_FIRST, {"obj": {"component_name": "Tool", "params": {}}}),
        (_SECOND, {"downstream": [_FIRST]}),
        ("Message:answer", {"downstream": ["begin"]}),
        ("VariableAssigner:draft", {"downstream": [_FIRST]}),
        ("VariableAssigner:draft", {"obj": {"component_name": "Begin", "params": {}}}),
    ],
)
def test_first_step_rejects_incomplete_ambiguous_or_non_form_edges(node_id: str, patch: dict[str, Any]) -> None:
    snapshot = _snapshot()
    snapshot["components"][node_id].update(patch)
    with pytest.raises(ValueError):
        first_position(snapshot)


def test_rejects_dynamic_tips_without_evaluating_them() -> None:
    with pytest.raises(ValueError, match=r"^Invalid or unsupported form\.$"):
        validate_position(paused_dsl(), (_FIRST,))


@pytest.mark.parametrize(
    "spec",
    [{"type": kind} for kind in ("file", "file-list", "person_data", "object", "array", "options", "unknown")]
    + [
        {},
        {"type": ["line"]},
        {"type": "line", "optional": 1},
        {"type": "line", "optional": "false"},
        {"type": "line", "options": ["private choice"]},
        {"type": "line", "_cpn_id": "private dependency"},
        {"type": "line", "name": "{env.private}"},
        {"type": "line", "options_source": {"url": "private target"}},
        {"type": "line", "value": {"type": "file", "value": "private"}},
    ],
)
def test_unsupported_or_dynamic_fields_are_not_downgraded_to_text(spec: dict[str, Any]) -> None:
    snapshot = _snapshot()
    snapshot["components"][_FIRST]["obj"]["params"]["inputs"]["private"] = spec
    with pytest.raises(ValueError, match=r"^Invalid or unsupported form\.$"):
        first_position(snapshot)


def test_optional_means_absent_not_null_and_values_are_not_templates() -> None:
    snapshot = _snapshot()
    snapshot["components"][_FIRST]["obj"]["params"]["inputs"]["comment"] = {"type": "paragraph", "optional": True}
    schema = validate_position(snapshot, (_FIRST, _SECOND))
    answer = _answer()
    answer[_SECOND]["count"] = -0.5
    validate_answer(schema, answer)
    answer[_FIRST]["comment"] = "字面量\n{env.private}"
    validate_answer(schema, answer)
    answer[_FIRST]["comment"] = None
    with pytest.raises(ValueError):
        validate_answer(schema, answer)


@pytest.mark.parametrize(
    ("field", "value"),
    [("approved", 0), ("approved", "false"), ("approved", None), ("name", False), ("name", "\ud800"), ("name", "x\x00"), ("name", {"value": "private"}), ("name", ["private"])],
)
def test_rejects_wrong_wire_values_without_echoing_input(field: str, value: object) -> None:
    answer = _answer()
    answer[_FIRST][field] = value
    with pytest.raises(ValueError, match=r"^Invalid or unsupported form\.$"):
        validate_answer(validate_position(_snapshot(), (_FIRST, _SECOND)), answer)


@pytest.mark.parametrize("number", [False, True, "0", float("nan"), float("inf"), -float("inf")])
def test_numbers_never_coerce(number: object) -> None:
    answer = _answer()
    answer[_SECOND]["count"] = number
    with pytest.raises(ValueError):
        validate_answer(validate_position(_snapshot(), (_FIRST, _SECOND)), answer)


def test_missing_and_extra_keys_reject_the_whole_group_even_with_shared_names() -> None:
    forms = validate_position(_snapshot(), (_FIRST, _SECOND))
    answer = _answer()
    first, second = answer[_FIRST], answer[_SECOND]
    for bad in [
        {_FIRST: first},
        {_FIRST: first, _SECOND: {"count": 0}},
        {_FIRST: first, _SECOND: {**second, "approved": True}},
        {_FIRST: first, _SECOND: second, "UserFillUp:unknown": {}},
        {_FIRST: second, _SECOND: first},
    ]:
        with pytest.raises(ValueError):
            validate_answer(forms, bad)
    validate_answer(forms, _answer())


@pytest.mark.parametrize("field", [{"type": "number"}, {"type": "file", "optional": False}, {"type": "number", "optional": 1}, {"type": "number", "optional": False, "value": 0}])
def test_frozen_schema_is_strict_on_readback(field: dict[str, Any]) -> None:
    forms = validate_position(_snapshot(), (_FIRST, _SECOND))
    forms[_SECOND]["count"] = field
    with pytest.raises(ValueError):
        validate_answer(forms, _answer())


@pytest.mark.parametrize("key", ["", "env.value", "{sys.query}", "draft@secret", "header\nbody", "__proto__"])
def test_hidden_or_executable_keys_are_never_projected(key: str) -> None:
    snapshot = _snapshot()
    snapshot["components"][_SECOND]["obj"]["params"]["inputs"][key] = {"type": "line"}
    with pytest.raises(ValueError, match=r"^Invalid or unsupported form\.$"):
        first_position(snapshot)


def test_schema_and_answer_sizes_are_bounded_in_utf8_bytes() -> None:
    snapshot = _snapshot()
    schema = validate_position(snapshot, (_FIRST, _SECOND))
    answer = _answer()
    answer[_FIRST]["name"] = "字" * 11000
    validate_answer(schema, answer)
    answer[_SECOND]["name"] = answer[_FIRST]["name"]
    with pytest.raises(ValueError):
        validate_answer(schema, answer)
    inputs = snapshot["components"][_FIRST]["obj"]["params"]["inputs"]
    inputs["字" * 43] = {"type": "line"}
    with pytest.raises(ValueError):
        first_position(snapshot)
    snapshot["components"][_FIRST]["obj"]["params"]["inputs"] = {str(i): {"type": "line"} for i in range(127)}
    with pytest.raises(ValueError):
        first_position(snapshot)
    many = tuple(f"UserFillUp:{i}" for i in range(33))
    for node in many:
        snapshot["components"][node] = snapshot["components"][_SECOND]
    with pytest.raises(ValueError):
        validate_position(snapshot, many)
