"""Project table columns without loading document metadata values or chunk IDs."""

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import and_, func
from sqlalchemy.sql.functions import Function

from api.db.db_models import Task


def task_owners() -> Function[dict[str, list[Any]]]:
    """Aggregate one document's task IDs, digests and reusable-range flags."""
    return func.jsonb_object_agg(Task.id, func.jsonb_build_array(Task.digest, and_(Task.progress >= 1, Task.chunk_ids != "")))


def active_ranges(owners: dict[str, list[Any]] | None, discovery: dict[str, dict[str, Any]]) -> tuple[dict[str, str], set[str]]:
    """Match the publishing task, or an actual reuse with retained chunks.

    A clear-first parse can produce the same digest with a new, empty task.
    Snapshots predating task IDs use their original digest-based ownership.
    """
    from api.db.services.document_task_service import base_task_digest

    active = {}
    retained = set()
    for identifier, (digest, reused) in (owners or {}).items():
        key = base_task_digest(digest) or identifier
        active[identifier] = key
        if reused or discovery.get(key, {}).get("task_id") in (None, identifier):
            retained.add(key)
    return active, retained


@dataclass
class TableColumns:
    """Preserve column order and keep indexing-only names separate from SQL fields."""

    fields: dict[str, str] = field(default_factory=dict)
    names: dict[str, None] = field(default_factory=dict)

    def add(self, schema: dict[str, Any]) -> None:
        self.fields.update(schema.get("field_map") or {})
        self.names.update(dict.fromkeys(schema.get("table_column_names") or ()))

    def remove(self, schema: dict[str, Any]) -> None:
        for key in schema.get("field_map", {}):
            self.fields.pop(key, None)
        for name in schema.get("table_column_names", ()):
            self.names.pop(name, None)

    def overlap(self, other: "TableColumns") -> dict[str, Any]:
        fields = {key: label for key, label in self.fields.items() if key in other.fields}
        names = [name for name in self.names if name in other.names]
        return {"field_map": fields, "table_column_names": names} if fields or names else {}

    def schema(self) -> dict[str, Any]:
        return {"field_map": self.fields, "table_column_names": list(self.names)}
