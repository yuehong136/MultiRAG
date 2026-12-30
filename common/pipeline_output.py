"""Keep raw index vectors out of detached pipeline history and preview snapshots."""

import re
from typing import Any

_INDEX_FIELD = re.compile(r"q_\d+_vec")
_VECTOR_FIELDS = frozenset({"vector", "embedding", "feature", "q_vec"})


def _numeric_array(value: Any) -> bool:
    return isinstance(value, list) and all(type(item) in (float, int) or _numeric_array(item) for item in value)


def remove_embedding_vectors(value: Any, *, preview: bool = False) -> None:
    """Modify a detached tree only. Generic field names may also hold user settings."""
    if isinstance(value, dict):
        for key in list(value):
            item = value[key]
            if _INDEX_FIELD.fullmatch(str(key)) or (preview and key in _VECTOR_FIELDS and _numeric_array(item)):
                del value[key]
            else:
                remove_embedding_vectors(item, preview=preview)
    elif isinstance(value, list):
        for item in value:
            remove_embedding_vectors(item, preview=preview)
