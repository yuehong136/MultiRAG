"""Read-only metadata shared with the native catalog. Never load tenant bindings here."""

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, TypeAdapter

from common.file_utils import get_project_base_directory

Limit = Annotated[int, Field(strict=True, ge=0)]


class Thinking(BaseModel):
    default_value: StrictBool
    clear_thinking: StrictBool


class CatalogEntry(BaseModel):
    # Only public metadata is projected, including inside nested objects.
    model_config = ConfigDict(hide_input_in_errors=True)

    name: StrictStr
    alias: list[StrictStr] = Field(default_factory=list)
    model_types: list[StrictStr] = Field(min_length=1)
    max_tokens: Limit | None = None
    max_completion_tokens: Limit | None = None
    max_dimension: Limit | None = None
    dimensions: list[Limit] | None = None
    max_documents: Limit | None = None
    max_chars: Limit | None = None
    thinking: Thinking | None = None


@lru_cache(maxsize=1)
def _load_catalog() -> tuple[list[CatalogEntry], dict[str, CatalogEntry]]:
    path = Path(get_project_base_directory("configs", "all_models.json"))
    rows = TypeAdapter(list[CatalogEntry]).validate_json(path.read_bytes())
    index: dict[str, CatalogEntry] = {}
    for row in rows:
        for name in (row.name, *row.alias):
            key = name.lower()
            if not name or name.strip() != name or key in index:
                raise ValueError("Invalid or ambiguous catalog identity")
            index[key] = row
    return rows, index


def list_all_models(page: int, size: int) -> tuple[list[dict[str, Any]], int]:
    rows, _ = _load_catalog()
    selected = rows[page * size : (page + 1) * size] if size else rows
    return [row.model_dump(exclude_none=True) for row in selected], len(rows)


def get_model_by_name_or_alias(name: str) -> dict[str, Any] | None:
    _, index = _load_catalog()
    row = index.get(name.lower())
    return row.model_dump(exclude_none=True) if row else None
