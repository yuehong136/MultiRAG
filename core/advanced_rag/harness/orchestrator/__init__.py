from ...agentic_rag import RAGTools
from ..pipeline import Pipeline
from ..planner import planner_node
from ..sufficiency import compute_fusion_score
from ..types import ClaimTarget, RouteDecision, Row, WorkflowPlan
from .agentic import agentic_research
from .decompose import decompose_and_search
from .direct import direct_search


async def orchestrator_loop(tools: RAGTools, query: str, route: RouteDecision, plan: WorkflowPlan) -> None:
    mode = tools.mode
    if mode.execution_strategy == "direct_search" or (not route.requires_decomposition and not mode.max_agent_cycles):
        await direct_search(tools, query)
        return

    async def run(claim: ClaimTarget) -> Row:
        if mode.max_agent_cycles:
            return await agentic_research(tools, claim, route.suggests_compilation)
        return await decompose_and_search(tools, claim)

    pipeline = Pipeline(mode.max_parallel_agents)
    seen: set[str] = {query.casefold()} if not mode.max_agent_cycles and route.requires_decomposition else set()
    pending = plan
    for cycle in range(mode.max_orchestrator_cycles):
        claims = tuple(claim for claim in pending.claims if claim.query.casefold() not in seen)
        before = len(tools.kbinfos["chunks"])
        if claims:
            seen.update(c.query.casefold() for c in claims)
            noun = "target" if len(claims) == 1 else "targets"
            await tools.progress(f"Checking {len(claims)} search {noun} (round {cycle + 1}).")
            for result in await pipeline.run(claims, run):
                tools.merge(tools.kbinfos, result)
        if not cycle and not route.requires_decomposition and tools.has_web:
            tools.merge(tools.kbinfos, await tools.web())
        await tools.progress("Checking sources and coverage.")
        verdict = await compute_fusion_score(query, plan, tools)
        tools.outcome = verdict.status
        if verdict.status == "sufficient" or not verdict.missing or cycle + 1 == mode.max_orchestrator_cycles:
            break
        if cycle and len(tools.kbinfos["chunks"]) == before:
            break
        if mode.execution_strategy == "deep_research":
            pending = await planner_node(query, route, tools, verdict.missing)
        else:
            pending = WorkflowPlan(tuple(ClaimTarget(q, q) for q in verdict.missing))
        if all(c.query.casefold() in seen for c in pending.claims):
            break
