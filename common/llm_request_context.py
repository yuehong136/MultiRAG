"""Per-turn, trusted identifiers for LiteLLM's optional user field."""

import contextvars
import logging

llm_request_context: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar("multirag_llm_request_context", default=None)


def set_llm_request_context(session_id: str | None = None, user_id: str | None = None) -> contextvars.Token[dict[str, str] | None]:
    context = {}
    if session_id:
        context["session_id"] = str(session_id)[:128]
    if user_id:
        context["user_id"] = str(user_id)[:128]
    return llm_request_context.set(context or None)


def reset_llm_request_context(token: contextvars.Token[dict[str, str] | None]) -> None:
    try:
        llm_request_context.reset(token)
    except (ValueError, RuntimeError):
        # A generator may be closed from another context after disconnection.
        logging.debug("LLM request context reset failed, clearing the active context")
        llm_request_context.set(None)


def current_llm_user() -> str | None:
    context = llm_request_context.get()
    if not context:
        return None
    return context.get("session_id") or context.get("user_id")
