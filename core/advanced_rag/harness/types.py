"""Bounded planning data. Provider output cannot change the execution budget."""

from dataclasses import dataclass
from typing import Any

Row = dict[str, Any]


@dataclass(frozen=True, slots=True)
class ExecutionStrategy:
    label: str
    execution_strategy: str
    max_claims: int
    max_orchestrator_cycles: int
    max_agent_cycles: int
    max_parallel_agents: int
    available_tools: tuple[str, ...]
    sufficiency_threshold: float
    partial_threshold: float
    timeout_seconds: int


@dataclass(frozen=True, slots=True)
class RouteDecision:
    question_type: str
    requires_decomposition: bool
    suggests_compilation: str = ""


@dataclass(frozen=True, slots=True)
class ClaimTarget:
    question: str
    query: str


@dataclass(frozen=True, slots=True)
class WorkflowPlan:
    claims: tuple[ClaimTarget, ...]


@dataclass(frozen=True, slots=True)
class SufficiencyVerdict:
    status: str
    missing: tuple[str, ...] = ()
