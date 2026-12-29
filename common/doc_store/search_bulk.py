"""Validate every item before advancing an Elasticsearch or OpenSearch checkpoint."""

from typing import Any

# A bulk item's free-form reason and nested causes can contain the entire
# offending document. Only expose known categories, never source snippets.
_BULK_ERROR_TYPES = {
    "mapper_parsing_exception",
    "document_parsing_exception",
    "illegal_argument_exception",
    "es_rejected_execution_exception",
    "version_conflict_engine_exception",
    "cluster_block_exception",
}


def bulk_failures(response: Any, documents: list[dict[str, Any]], backend: str) -> list[str]:
    items = response.get("items")
    if not isinstance(response.get("errors"), bool) or not isinstance(items, list) or len(items) != len(documents):
        return [f"Incomplete {backend} bulk response"]
    failures = []
    for item, document in zip(items, documents, strict=True):
        result = item.get("index") if isinstance(item, dict) else None
        if not isinstance(result, dict) or type(result.get("status")) is not int or result.get("_id") != str(document["id"]):
            failures.append(f"{document['id']}:invalid bulk item")
            continue
        if 200 <= result["status"] < 300 and result.get("error") is None:
            continue
        category = f"HTTP {result['status']}"
        if len(failures) < 5 and isinstance(result.get("error"), dict):
            kind = result["error"].get("type")
            if isinstance(kind, str) and kind in _BULK_ERROR_TYPES:
                category = kind
        failures.append(f"{document['id']}:{category}")
    if response["errors"] and not failures:
        return [f"{backend} bulk write failed without item errors"]
    return failures
