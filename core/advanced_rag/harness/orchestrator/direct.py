from ...agentic_rag import RAGTools
from ...think_log import Stage


async def direct_search(tools: RAGTools, query: str) -> None:
    await tools.progress(Stage.DIRECT)
    tools.merge(tools.kbinfos, await tools._retrieve_information(query))
    tools.outcome = "sufficient" if tools.kbinfos["chunks"] else "insufficient"
