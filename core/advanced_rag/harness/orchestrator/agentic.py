from ...agentic_rag import RAGTools
from ..agent import research_agent_loop
from ..types import ClaimTarget, Row


async def agentic_research(tools: RAGTools, claim: ClaimTarget, hint: str) -> Row:
    return await research_agent_loop(tools, claim, hint)
