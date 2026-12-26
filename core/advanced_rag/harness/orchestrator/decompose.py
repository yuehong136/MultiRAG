from ...agentic_rag import RAGTools
from ..types import ClaimTarget, Row


async def decompose_and_search(tools: RAGTools, claim: ClaimTarget) -> Row:
    return await tools.lookup(claim.query)
