"""Rerank upstreams that do not take the request the gateway accepts.

``POST /v1/rerank`` takes the Cohere/Jina request (``model``, ``query``,
``documents``, ``top_n``, ``return_documents``) and most upstreams are sent
it unchanged. DashScope's native text-rerank service nests the same fields
and answers in its own envelope, so its request and response are rewritten
here. Nothing else about the call differs.
"""

import json
from typing import Any

from api.model_gateway.catalog import DASHSCOPE

# Request fields DashScope takes as ``parameters``.
_DASHSCOPE_PARAMETERS = ("top_n", "return_documents", "instruct")


def _document_text(document: Any) -> Any:
    """Cohere also accepts ``{"text": ...}`` documents; DashScope takes the text."""
    if isinstance(document, dict) and isinstance(document.get("text"), str):
        return document["text"]
    return document


def to_upstream(dialect: str, body: dict[str, Any]) -> dict[str, Any]:
    """The request as the upstream expects it; ``body`` already names the upstream model."""
    if dialect != DASHSCOPE:
        return body
    documents = body.get("documents")
    parameters = {name: body[name] for name in _DASHSCOPE_PARAMETERS if body.get(name) is not None}
    if str(body.get("model") or "").startswith("qwen3-rerank"):
        # The model rejects the parameter; the rerank driver leaves it out for the same reason.
        parameters.pop("return_documents", None)
    return {
        "model": body.get("model"),
        "input": {"query": body.get("query"), "documents": [_document_text(item) for item in documents] if isinstance(documents, list) else documents},
        "parameters": parameters,
    }


def from_upstream(dialect: str, raw: bytes) -> bytes:
    """A successful upstream answer in the Cohere/Jina shape. Raises ``ValueError`` when it cannot be read."""
    if dialect != DASHSCOPE:
        return raw
    payload = json.loads(raw)
    results = payload["output"]["results"] if isinstance(payload, dict) and isinstance(payload.get("output"), dict) else None
    if not isinstance(results, list):
        raise ValueError("The rerank service returned no results.")
    answer: dict[str, Any] = {"id": payload.get("request_id"), "results": results}
    usage = payload.get("usage")
    tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
    if type(tokens) is int:
        # Jina reports usage, Cohere reports meta.tokens; callers read one or the other.
        answer["usage"] = {"total_tokens": tokens}
        answer["meta"] = {"tokens": {"input_tokens": tokens}}
    return json.dumps(answer, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def error_from_upstream(dialect: str, raw: bytes) -> bytes:
    """An upstream's rejection in the gateway's error envelope; unreadable bodies are relayed as they are."""
    if dialect != DASHSCOPE:
        return raw
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return raw
    if not isinstance(payload, dict) or isinstance(payload.get("error"), dict):
        return raw
    code, message = payload.get("code"), payload.get("message")
    error = {
        "message": message if isinstance(message, str) else "The rerank service rejected the request.",
        "type": "invalid_request_error",
        "param": None,
        "code": code if isinstance(code, str) else None,
    }
    return json.dumps({"error": error, "request_id": payload.get("request_id")}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
