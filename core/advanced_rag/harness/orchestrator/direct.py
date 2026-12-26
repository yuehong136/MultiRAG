from ...agentic_rag import RAGTools


async def direct_search(tools: RAGTools, query: str) -> None:
    tools.merge(tools.kbinfos, await tools._retrieve_information(query))
    tools.outcome = "sufficient" if tools.kbinfos["chunks"] else "insufficient"
