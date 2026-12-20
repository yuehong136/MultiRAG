"""Explicit Canvas references split once, even in nested iteration output keys."""

from types import SimpleNamespace

from agent.canvas import Canvas
from agent.component.iterationitem import IterationItem
from agent.component.message import Message


def test_at_in_output_key_preserved_for_lookup_and_assignment() -> None:
    canvas = object.__new__(Canvas)
    values: dict[str, object] = {}
    canvas.components = {"node": {"obj": SimpleNamespace(output=values.get, set_output=values.__setitem__)}}
    ref = "{node@name@host.part}"
    assert canvas.is_reff(ref)
    canvas.set_variable_value(ref, 42)
    assert values == {"name@host": {"part": 42}}
    assert canvas.get_variable_value(ref) == 42
    assert canvas.get_value_with_variable(f"Value {ref} units") == "Value 42 units"
    assert canvas.get_value_with_variable(f"Value {{ {ref} }} units") == "Value 42 units"
    canvas.dsl = {"graph": {"nodes": [{"id": "node", "data": {"name": "Source"}}]}}
    message = object.__new__(Message)
    message._canvas = canvas
    element = message.get_input_elements_from_text(f"Value {ref}")["node@name@host.part"]
    assert element["name"] == "Source@name@host.part" and element["value"] == 42
    canvas.set_variable_value("node@key@one@two", False)
    assert canvas.get_variable_value("node@key@one@two") is False


def test_at_in_iteration_output_key() -> None:
    item = object.__new__(IterationItem)
    canvas = object.__new__(Canvas)
    values: dict[str, object] = {}
    parent = SimpleNamespace(
        _id="loop", component_name="Iteration", _param=SimpleNamespace(outputs={"found": {"ref": "node@user@host"}}), output=values.get, set_output=values.__setitem__, get_parent=lambda: None
    )
    source = SimpleNamespace(get_parent=lambda: parent, output={"user@host": 7}.get)
    canvas.components = {"item": {"obj": item, "parent_id": "loop"}, "loop": {"obj": parent}, "node": {"obj": source}}
    item._canvas = canvas
    item._id = "item"
    item.output_collation()
    item.output_collation()
    assert values == {"found": [7, 7]}
