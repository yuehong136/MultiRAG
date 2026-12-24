"""What a trusted host declares about each tool. Nothing a server says about itself counts."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Literal


@dataclass(frozen=True, slots=True)
class Action:
    """What has to be known about a tool before it may change anything outside.

    Two connections to one account need the same ``account``. The business key
    is made of the arguments named in ``key``. A tool without one gets the ID of
    its command as ``key_argument`` instead. ``lookup`` is a tool of the same
    server that takes the same key and changes nothing.
    """

    account: str
    operation: str
    lookup: str
    # The field of a result that holds the receiver's own number. A lookup without it has found nothing.
    reference: str
    key: tuple[str, ...] = ()
    key_argument: str = ""
    # Values of the field "code" that prove that nothing was changed.
    refusals: frozenset[str] = frozenset()
    # How long the receiver applies the same key only once. None if it does not promise that.
    idempotent: timedelta | None = None
    approval: bool = False

    def __post_init__(self) -> None:
        if not (self.account and self.operation and self.lookup and self.reference) or bool(self.key) == bool(self.key_argument):
            raise ValueError("An action needs an account, an operation, a lookup, a reference and one kind of key")
        if self.idempotent is not None and self.idempotent <= timedelta():
            raise ValueError("The promise of a receiver cannot be empty")

    def business_key(self, arguments: Mapping[str, Any]) -> dict[str, Any] | None:
        """The arguments that name the document, or None if one of them is missing or ambiguous."""
        key = {name: arguments.get(name) for name in self.key}
        for value in key.values():
            if isinstance(value, bool) or not isinstance(value, (str, int)) or not str(value) or str(value) != str(value).strip():
                return None
        return key


@dataclass(frozen=True, slots=True)
class ToolPolicy:
    """``effect`` and ``replay_mode`` have the meaning of an MCP delegation policy."""

    server_id: str
    tool: str
    effect: Literal["read", "prepare", "side_effect"]
    replay_mode: Literal["reusable", "single_use"]
    action: Action | None = field(default=None)

    def __post_init__(self) -> None:
        if not self.server_id or not self.tool:
            raise ValueError("A tool policy names its server and its tool")

    @property
    def usable(self) -> bool:
        if self.effect == "read":
            return self.replay_mode == "reusable" and self.action is None
        return self.effect == "side_effect" and self.replay_mode == "single_use" and self.action is not None

    @property
    def revision(self) -> str:
        """Changes with every part of the declaration, so nobody has to remember to raise a number."""
        parts: list[Any] = [self.server_id, self.tool, self.effect, self.replay_mode]
        if (action := self.action) is not None:
            promise = action.idempotent.total_seconds() if action.idempotent else None
            parts += [action.account, action.operation, action.lookup, action.reference, action.key, action.key_argument, sorted(action.refusals), promise, action.approval]
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


class Tools:
    """The declared tools. An undeclared or unusable one is refused everywhere."""

    def __init__(self, policies: Iterable[ToolPolicy] = ()) -> None:
        self._policies: dict[tuple[str, str], ToolPolicy] = {}
        for policy in policies:
            if (policy.server_id, policy.tool) in self._policies:
                raise ValueError("A tool is declared twice")
            self._policies[policy.server_id, policy.tool] = policy

    def find(self, server_id: str, tool: str) -> ToolPolicy | None:
        policy = self._policies.get((server_id, tool))
        return policy if policy is not None and policy.usable else None


NO_TOOLS = Tools()
