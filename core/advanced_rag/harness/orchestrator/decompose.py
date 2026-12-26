from ...agentic_rag import RAGTools
from ...think_log import Stage
from ..types import ClaimTarget, Row


async def decompose_and_search(tools: RAGTools, claim: ClaimTarget) -> Row:
    await tools.progress(Stage.SEARCH)
    return await tools.lookup(claim.query)
