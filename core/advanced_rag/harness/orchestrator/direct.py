from ...agentic_rag import RAGTools
from ...think_log import Stage
from ..tools.search import hybrid_search


async def direct_search(tools: RAGTools, query: str) -> None:
    await tools.progress(Stage.DIRECT)
    result = await hybrid_search(tools, query, use_compiled=True)
    if tools.has_web:
        tools.user_question = tools.user_question or query
        tools.merge(result, await tools.web())
    tools.merge(tools.kbinfos, result)
    tools.outcome = "sufficient" if tools.kbinfos["chunks"] else "insufficient"
