"""What a host may declare about a tool, and what makes two calls the same action."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from api.run_platform.actions import action_digest, key_digest
from api.run_platform.tools import Action, ToolPolicy, Tools

PAY: dict[str, Any] = {"account": "bank-1", "operation": "pay", "lookup": "status", "reference": "number", "key": ("order",)}


def policy(server: str = "mcp-a", **changes: Any) -> ToolPolicy:
    return ToolPolicy(server, "pay", "side_effect", "single_use", Action(**(PAY | changes)))


@pytest.mark.parametrize(
    "change",
    [{"account": ""}, {"operation": ""}, {"lookup": ""}, {"reference": ""}, {"key": ()}, {"key_argument": "request"}, {"idempotent": timedelta()}],
)
def test_an_incomplete_action_cannot_be_declared(change: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        Action(**(PAY | change))


@pytest.mark.parametrize(
    ("effect", "replay", "action", "usable"),
    [
        ("read", "reusable", False, True),
        ("read", "single_use", False, False),
        ("read", "reusable", True, False),
        ("prepare", "reusable", False, False),
        ("prepare", "single_use", True, False),
        ("side_effect", "single_use", False, False),
        ("side_effect", "reusable", True, False),
        ("side_effect", "single_use", True, True),
    ],
)
def test_only_a_plain_read_or_a_complete_action_is_usable(effect: Any, replay: Any, action: bool, usable: bool) -> None:
    declared = ToolPolicy("mcp-a", "tool", effect, replay, Action(**PAY) if action else None)
    assert (Tools([declared]).find("mcp-a", "tool") is declared) == usable
    assert Tools([declared]).find("mcp-b", "tool") is None


def test_a_tool_has_one_declaration() -> None:
    with pytest.raises(ValueError):
        Tools([policy(), policy(account="bank-2")])


@pytest.mark.parametrize("value", [None, "", " A-1", "A-1\n", True, 1.5, ["A-1"], {"id": 1}])
def test_an_ambiguous_business_key_is_none(value: Any) -> None:
    assert Action(**PAY).business_key({"order": value, "amount": 1}) is None


def test_a_number_and_its_text_are_one_document() -> None:
    action = Action(**(PAY | {"key": ("book", "order")}))
    keys = [action.business_key({"book": "x", "order": order}) for order in (17, "17", 18)]
    digests = [key_digest(key) for key in keys if key is not None]
    assert digests[0] == digests[1] != digests[2] and len(digests) == 3
    # The parts do not run into each other.
    assert key_digest({"a": "x1", "b": "7"}) != key_digest({"a": "x", "b": "17"})


def test_two_connections_to_one_account_ask_for_the_same_action() -> None:
    first, second = policy("mcp-a").action, policy("mcp-b").action
    assert first is not None and second is not None
    given = {"order": "A-1", "amount": 100}
    assert action_digest(first, given) == action_digest(second, dict(reversed(given.items())))
    assert action_digest(first, given) != action_digest(first, given | {"amount": 120})
    other = Action(**(PAY | {"account": "bank-2"}))
    assert action_digest(first, given) != action_digest(other, given)


def test_the_platform_sets_the_key_of_a_tool_without_a_document() -> None:
    action = Action(**(PAY | {"key": (), "key_argument": "request"}))
    assert action.business_key({"amount": 1}) == {}
    assert action_digest(action, {"amount": 1}) == action_digest(action, {"amount": 1, "request": "from the model"})


def test_every_part_of_a_declaration_changes_its_revision() -> None:
    changes: list[dict[str, Any]] = [
        {},
        {"account": "bank-2"},
        {"operation": "refund"},
        {"lookup": "find"},
        {"reference": "id"},
        {"key": ("order", "amount")},
        {"key": (), "key_argument": "request"},
        {"refusals": frozenset({"closed"})},
        {"idempotent": timedelta(hours=1)},
        {"approval": True},
    ]
    assert len({policy(**change).revision for change in changes} | {policy("mcp-b").revision}) == len(changes) + 1
    assert policy(refusals=frozenset({"a", "b"})).revision == policy(refusals=frozenset({"b", "a"})).revision
