"""What a trusted host declares about each tool. Nothing a server says about itself counts."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class ToolPolicy:
    """``effect`` and ``replay_mode`` have the meaning of an MCP delegation policy."""

    server_id: str
    tool: str
    effect: Literal["read", "prepare", "side_effect"]
    replay_mode: Literal["reusable", "single_use"]

    def __post_init__(self) -> None:
        if not self.server_id or not self.tool:
            raise ValueError("A tool policy names its server and its tool")

    @property
    def usable(self) -> bool:
        return self.effect == "read" and self.replay_mode == "reusable"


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
