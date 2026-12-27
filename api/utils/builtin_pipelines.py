"""Static ingestion templates shared with the Go binary. Never load tenant canvases here."""

import json
import re
from copy import deepcopy
from functools import cache
from pathlib import Path
from typing import Any

from api.utils.document_pipeline_validation import validate_document_pipeline
from common import settings

_TEMPLATES = Path(__file__).resolve().parents[2] / "agent" / "templates"
_PREFIX = "ingestion_pipeline_"


def canonical_parser_id(parser_id: str) -> str:
    return "general" if parser_id == "naive" else parser_id


def _label(value: Any, fallback: str) -> str:
    if isinstance(value, dict):
        values = [value.get("en"), *[value[key] for key in sorted(value)]]
    else:
        values = [value]
    return next((item.strip() for item in values if isinstance(item, str) and item.strip()), fallback)


@cache
def _registry() -> dict[str, dict[str, Any]]:
    catalog: dict[str, dict[str, Any]] = {}
    for path in sorted(_TEMPLATES.glob(f"{_PREFIX}*.json")):
        parser_id = path.stem.removeprefix(_PREFIX)
        if not re.fullmatch("[a-z][a-z0-9_]*", parser_id) or parser_id == "naive":
            raise ValueError("Invalid builtin pipeline filename")
        template = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(template, dict):
            raise ValueError("Invalid builtin pipeline template")
        validate_document_pipeline(template.get("dsl"))
        item = {"id": parser_id, "title": _label(template.get("title"), parser_id), "filename": path.name, "dsl": template["dsl"]}
        if description := _label(template.get("description"), ""):
            item["description"] = description
        catalog[parser_id] = item
    if "general" not in catalog:
        raise ValueError("Missing default builtin pipeline")
    return catalog


def parser_unavailable_reason(parser_id: str | None) -> str | None:
    """`tag` chunking 在 Infinity/Milvus 暂不支持（承接旧 web 守卫）。返回错误信息或 None。"""
    if not parser_id or str(parser_id).lower() != "tag":
        return None
    if settings.DOC_ENGINE_INFINITY:
        return "The chunking method Tag has not been supported by Infinity yet."
    if settings.DOC_ENGINE == "milvus":
        return "The chunking method Tag has not been supported by milvus yet."
    return None


def list_builtin_pipelines() -> list[dict[str, Any]]:
    return [{**{k: v for k, v in item.items() if k != "dsl"}, "enabled": parser_unavailable_reason(parser_id) is None} for parser_id, item in _registry().items()]


def builtin_pipeline_dsl(pipeline_id: str) -> dict[str, Any] | None:
    """Return an independent copy of a bundled graph, never a user canvas."""
    item = _registry().get(canonical_parser_id(pipeline_id.strip()))
    return deepcopy(item["dsl"]) if item is not None else None


def is_builtin_parser(parser_id: object) -> bool:
    return isinstance(parser_id, str) and canonical_parser_id(parser_id) in _registry()


def builtin_parser_error() -> str:
    options = [repr(key) for key in _registry()]
    return "Input should be " + (", ".join(options[:-1]) + " or " if len(options) > 1 else "") + options[-1]
