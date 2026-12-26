"""What a trusted host declares about each tool, and whom it asks. Nothing a server says about itself counts."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol, runtime_checkable

from sqlalchemy.ext.asyncio import AsyncSession

from common.mcp_outbound import service_address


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
    # How long the receiver applies the same key only once, also while the first request is
    # still under way. None if it does not promise that.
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
    # The declaration is about the server at this place. An owner can point the same ID to another one.
    address: str = ""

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
        parts: list[Any] = [self.server_id, self.tool, self.effect, self.replay_mode, self.address]
        if (action := self.action) is not None:
            promise = action.idempotent.total_seconds() if action.idempotent else None
            parts += [action.account, action.operation, action.lookup, action.reference, action.key, action.key_argument, sorted(action.refusals), promise, action.approval]
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Proposal:
    """One action that a person has to confirm. ``digest`` fixes its arguments, and their text is only there to be summarized."""

    run_id: str
    command_id: str
    tenant_id: str
    principal: Mapping[str, str] = field(repr=False)
    server_id: str
    tool: str
    digest: str
    arguments: Mapping[str, Any] = field(repr=False)


@dataclass(frozen=True, slots=True)
class Confirmation:
    state: Literal["pending", "confirmed", "cancelled", "expired", "consumed"]
    expires_at: datetime

    def verdict(self, now: datetime) -> Literal["pending", "confirmed", "declined"]:
        """What it is worth to an action that has not been sent. A confirmation that came too late is worth nothing."""
        if now >= self.expires_at or self.state not in ("pending", "confirmed"):
            return "declined"
        return "pending" if self.state == "pending" else "confirmed"


@runtime_checkable
class Approvals(Protocol):
    """The service that keeps the confirmation records, and checks itself who confirms.

    Every method takes part in the transaction of the caller, who holds the
    lock of the Run. A person's decision has to go through ``approvals.decide``.
    """

    async def propose(self, db: AsyncSession, proposal: Proposal) -> str:
        """Create a pending record, and return its ID."""
        ...

    async def read(self, db: AsyncSession, refs: Collection[str]) -> Mapping[str, Confirmation]:
        """The records as they are now. An unknown one is left out."""
        ...

    async def consume(self, db: AsyncSession, ref: str, digest: str) -> bool:
        """Use up a confirmed record that is still valid for exactly these arguments. It works once."""
        ...


class Tools:
    """The declared tools. An undeclared or unusable one is refused everywhere."""

    def __init__(self, policies: Iterable[ToolPolicy] = (), approvals: Approvals | None = None) -> None:
        self.approvals = approvals
        self._policies: dict[tuple[str, str], ToolPolicy] = {}
        for policy in policies:
            if (policy.server_id, policy.tool) in self._policies:
                raise ValueError("A tool is declared twice")
            self._policies[policy.server_id, policy.tool] = policy

    @property
    def act(self) -> bool:
        """Whether any of them can change something outside."""
        return any(policy.effect == "side_effect" for policy in self._policies.values())

    def find(self, server_id: str, tool: str, url: str | None = None) -> ToolPolicy | None:
        """``url`` is where the server is now, if the caller knows it."""
        policy = self._policies.get((server_id, tool))
        if policy is None or not policy.usable or (policy.action is not None and policy.action.approval and self.approvals is None):
            return None
        if policy.address and url is not None:
            try:
                if service_address(url) != policy.address:
                    return None
            except ValueError:
                return None
        return policy


NO_TOOLS = Tools()
