"""Tenant-owned compilation groups. Saved child IDs survive renames and reordering."""

from __future__ import annotations

import json
import logging
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import uuid4

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import column, func, or_, select, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.db.db_models import CompilationTemplateGroup as Group
from api.db.db_models import Tenant, TenantModel, TenantModelInstance, TenantModelProvider
from api.db.model_contract import MODEL_TYPE_BITS, parse_model_id
from api.db.services.provider_model_resolution import model_records
from api.utils.compiler_selector import BUILTIN_FIELD, TEMPLATE_FIELD, CompilerSelection, compiler_selection
from api.utils.compiler_selector import GROUP_FIELD as GROUP_FIELD

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
TEMPLATES_DIR = Path(__file__).parents[1] / "init_data" / "compilation_templates"


def template_mode(config: dict[str, Any]) -> str:
    """Canonical Wiki organization for persisted, submitted and built-in templates."""
    if "plan" in config:
        raise ValueError("Use Wiki mode instead of plan")
    value = config.get("mode")
    if value is None:
        return "entity"
    if isinstance(value, str) and (mode := value.strip().lower()) in {"", "entity", "topic"}:
        return mode or "entity"
    raise ValueError("Wiki mode must be entity or topic")


class Template(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    id: str | None = None
    name: Name
    description: str = Field(default="", max_length=1024)
    kind: Literal["wiki", "tree", "mind_map", "page_index", "timeline", "knowledge_graph", "session_graph", "session_essence", "empty", "hypergraph", "list", "set"]
    config: dict[str, Any]

    @model_validator(mode="after")
    def validate_config(self) -> Template:
        if self.kind == "wiki":
            self.config = {**self.config, "mode": template_mode(self.config)}
        cfg = self.config
        if len(self.name.encode()) > 128 or len(json.dumps(cfg, ensure_ascii=False, allow_nan=False)) > 65535:
            raise ValueError("Template name or configuration is too long")
        kind = "knowledge_graph" if self.kind in {"session_graph", "session_essence"} else self.kind
        if cfg.get("kind", self.kind) != kind or len(str(cfg.get("global_rules", ""))) > 4096:
            raise ValueError("Invalid template kind or rules")
        if not isinstance(cfg.get("rechunk", False), bool) or not isinstance(cfg.get("rechunk_rules", ""), str):
            raise ValueError("Expected a semantic rechunking switch and text rules")
        if cfg.get("rechunk") and self.kind in {"wiki", "tree", "empty", "session_graph", "session_essence"}:
            raise ValueError("Semantic rechunking requires a document structure template")
        if kind == "wiki" and ("page_example" in cfg or not all(isinstance(cfg.get(key, ""), str) for key in ("instruction", "example"))):
            raise ValueError("Expected Wiki instruction and example strings")
        synthesis = cfg.get("synthesis", {})
        if not isinstance(synthesis, dict) or not isinstance(synthesis.get("enabled", False), bool):
            raise ValueError("Invalid synthesis settings")
        if synthesis.get("enabled"):
            example = synthesis.get("example")
            if kind != "knowledge_graph" or synthesis.get("compile_kwd", "artifact_page") not in ("essence", "artifact_page"):
                raise ValueError("Invalid synthesis output")
            if not isinstance(example, str) or not example.strip() or len(example) > 4096:
                raise ValueError("Invalid synthesis example")
        if cfg.get("llm_id") and not parse_model_id(cfg["llm_id"]):
            raise ValueError("Expected a registered chat model ID")
        if not isinstance(cfg.get("raptor", {}), dict):
            raise ValueError("Invalid RAPTOR configuration")
        if kind == "tree":
            settings = dict(cfg.get("raptor", {}))
            order = settings.setdefault("tree_order", 4)
            if type(order) is not int or not 2 <= order <= 16:
                raise ValueError("Tree order must be an integer between 2 and 16")
            if type(settings.get("max_token", 512)) is not int or settings.get("max_token", 512) < 1:
                raise ValueError("Invalid tree summary length")
            settings.pop("threshold", None)
            self.config = {**cfg, "raptor": settings}
        for section, keys in (("entity", ("type", "description")), ("relation", ("type", "description")), ("claim", ("statement", "subject")), ("concept", ("term", "definition_excerpt"))):
            block = cfg.get(section, {})
            if not isinstance(block, dict) or not isinstance(block.get("fields", []), list):
                raise ValueError("Invalid template fields")
            seen = set()
            for item in block.get("fields", []):
                if isinstance(item, dict) and self.kind == "tree" and not any(item.values()):
                    continue
                if not isinstance(item, dict) or any(not isinstance(item.get(key), str) or not item[key].strip() or len(item[key]) > 1024 for key in keys) or len(str(item.get("rule", ""))) > 1024:
                    raise ValueError(f"Invalid {section} field")
                if keys[0] == "type":
                    if item["type"].strip() in seen:
                        raise ValueError("Duplicate field type")
                    seen.add(item["type"].strip())
        return self


class GroupPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: Name | None = None
    description: str | None = Field(default=None, max_length=1024)
    templates: list[Template] | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def validate_group(self) -> GroupPatch:
        if any(getattr(self, k) is None for k in self.model_fields_set) or (self.name and len(self.name.encode()) > 128):
            raise ValueError("Invalid group fields")
        if self.templates:
            if len({t.name for t in self.templates}) != len(self.templates):
                raise ValueError("Duplicate template name within group")
            validate_combination([t.model_dump() for t in self.templates], single_group=True)
        return self


class GroupCreate(GroupPatch):
    name: Name
    templates: list[Template] = Field(min_length=1, max_length=64)


def validate_combination(templates: list[dict[str, Any]], *, single_group: bool = False) -> None:
    wiki_count = sum(t["kind"] == "wiki" for t in templates)
    if wiki_count > 1 or (single_group and wiki_count and len(templates) != 1):
        raise ValueError("A wiki template must have its own group and can be selected only once")
    if sum(t["kind"] == "tree" and bool(t["config"].get("raptor", {}).get("rechunk")) for t in templates) > 1:
        raise ValueError("Only one tree may enable rechunking")


def compilation_group_ids(config: object) -> list[str]:
    """Normalize the dataset selection, preserving the order of the groups."""
    if not isinstance(config, dict):
        return []
    raw = config.get(GROUP_FIELD)
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return list(dict.fromkeys(key.strip() for key in raw if isinstance(key, str) and key.strip()))


def resolve_templates(db: Session, tenant_id: str, config: dict[str, Any], *, lock: bool = False) -> list[dict[str, Any]]:
    ids = compilation_group_ids(config)
    if not ids:
        return []
    query = select(Group).where(Group.tenant_id == tenant_id, Group.id.in_(ids)).order_by(Group.id)
    if lock:
        query = query.with_for_update(read=True).execution_options(populate_existing=True)
    groups = {g.id: g for g in db.scalars(query)}
    if set(ids) != set(groups):
        raise ValueError("Unknown compilation group")
    templates = []
    seen: set[str] = set()
    for group_id in ids:
        for template in groups[group_id].templates:
            key = template.get("id")
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            templates.append(template)
    validate_combination(templates)
    return deepcopy(templates)


async def saved_template_names(db: AsyncSession, tenant_id: str, template_ids: set[str]) -> dict[str, str]:
    """Resolve published child IDs even when a pipeline left no parser group binding."""
    if not template_ids:
        return {}
    children = func.jsonb_array_elements(Group.templates).table_valued(column("value", JSONB)).lateral()
    key = children.c.value["id"].astext
    name = children.c.value["name"].astext
    # Legacy duplicate IDs must not select a different group's name arbitrarily.
    query = select(key, func.min(name)).select_from(Group).join(children, true()).where(Group.tenant_id == tenant_id, key.in_(template_ids)).group_by(key).having(func.count() == 1)
    return {identity: label for identity, label in await db.execute(query) if isinstance(identity, str) and isinstance(label, str) and label.strip()}


def selected_templates(db: Session, tenant_id: str, selections: set[CompilerSelection], *, lock: bool = False) -> dict[CompilerSelection, tuple[str, list[dict[str, Any]]]]:
    """Resolve a batch in one tenant. Never choose between duplicate child IDs."""
    if not tenant_id or not selections:
        return {}
    groups = {item.value for item in selections if item.field == GROUP_FIELD}
    children = {item.value for item in selections if item.field == TEMPLATE_FIELD}
    result: dict[CompilerSelection, tuple[str, list[dict[str, Any]]]] = {}
    if any(item.field == BUILTIN_FIELD for item in selections):
        for entry in builtin_templates():
            key = CompilerSelection(BUILTIN_FIELD, entry["id"])
            if key in selections:
                result[key] = ("", [deepcopy(entry)])
    if not groups and not children:
        return result
    filters = [Group.id.in_(groups)]
    if children:
        values = func.jsonb_array_elements(Group.templates).table_valued(column("value", JSONB))
        filters.append(select(1).select_from(values).where(values.c.value["id"].astext.in_(children)).correlate(Group).exists())
    query = select(Group).where(Group.tenant_id == tenant_id, or_(*filters)).order_by(Group.id)
    if lock:
        query = query.with_for_update(read=True).execution_options(populate_existing=True)
    ambiguous: set[CompilerSelection] = set()
    for group in db.scalars(query):
        if group.id in groups:
            result[CompilerSelection(GROUP_FIELD, group.id)] = (group.id, group.templates)
        for template in group.templates:
            if not isinstance(template, dict) or not isinstance(child := template.get("id"), str) or child not in children:
                continue
            selection = CompilerSelection(TEMPLATE_FIELD, child)
            if selection in result:
                ambiguous.add(selection)
            result[selection] = (group.id, [template])
    return {item: value for item, value in result.items() if item not in ambiguous}


def resolve_pipeline_templates(db: Session, tenant_id: str, params: dict[str, Any], *, lock: bool = False) -> list[dict[str, Any]]:
    selection = compiler_selection(params)
    group, templates = selected_templates(db, tenant_id, {selection}, lock=lock).get(selection, ("", []))
    if not templates:
        raise ValueError("Compilation template unavailable")
    seen: set[str] = set()
    for item in templates:
        if not isinstance(item, dict) or not isinstance(key := item.get("id"), str) or not key.strip() or key in seen:
            raise ValueError("Invalid compilation template identity")
        seen.add(key)
        Template.model_validate({"id": key, "name": item.get("name", item.get("display_name", key)), "kind": item.get("kind"), "config": item.get("config")})
    validate_combination(templates, single_group=True)
    return [{**deepcopy(t), "pipeline_origin_group": group} for t in templates if t["kind"] != "wiki"]


@lru_cache(maxsize=1)
def builtin_templates() -> list[dict[str, Any]]:
    templates = [{"id": file.stem, "description": "", **yaml.safe_load(file.read_text(encoding="utf-8"))} for file in TEMPLATES_DIR.glob("*.yaml")]
    return sorted(templates, key=lambda t: t["display_name"])


def load_wiki_presets_from_files() -> list[dict[str, str]]:
    """Read operator-editable page structures without seeding or caching them."""
    directory = TEMPLATES_DIR / "wiki"
    if not directory.is_dir():
        logging.warning("Missing wiki presets directory: %s", directory)
        return []
    presets = []
    for path in sorted(directory.iterdir()):
        if path.suffix not in {".yaml", ".yml"} or not path.is_file():
            continue
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError):
            logging.exception("Unable to load wiki preset %s", path)
            continue
        if not isinstance(doc, dict):
            logging.warning("Wiki preset is not a mapping: %s", path)
            continue
        presets.append(
            {
                "id": path.stem,
                "topic": str(doc.get("topic") or "").strip(),
                "instruction": str(doc.get("instruction") or ""),
                "example": str(doc.get("example") or ""),
            }
        )
    return presets


async def default_model(db: AsyncSession, tenant: str) -> str:
    return await db.scalar(select(Tenant.tenant_llm_id).where(Tenant.id == tenant)) or ""


def render_templates(templates: list[dict[str, Any]], model: str) -> list[dict[str, Any]]:
    rows = []
    for template in templates:
        config = template["config"]
        rendered = {**config, "llm_id": config.get("llm_id") or model}
        if template["kind"] == "wiki":
            rendered["mode"] = template_mode(config)
        rows.append({**template, "config": rendered})
    return rows


def render_group(group: Group, model: str) -> dict[str, Any]:
    return {**{k: getattr(group, k) for k in ("id", "name", "description", "scope", "create_time", "update_time")}, "templates": render_templates(group.templates, model)}


async def save_group(db: AsyncSession, tenant: str, group: Group, body: GroupPatch) -> dict[str, Any]:
    if body.name is not None:
        group.name = body.name
    if body.description is not None:
        group.description = body.description
    if body.templates:
        model_ids = {t.config["llm_id"] for t in body.templates if t.config.get("llm_id")}
        if model_ids:
            stmt = model_records().where(
                TenantModel.id.in_(model_ids),
                TenantModelProvider.tenant_id == tenant,
                TenantModel.status == "active",
                TenantModelInstance.status == "active",
                TenantModelProvider.status == "active",
                TenantModel.model_type.bitwise_and(MODEL_TYPE_BITS["chat"]) != 0,
            )
            if {row.id for row in await db.scalars(stmt)} != model_ids:
                raise ValueError("Unknown or unavailable chat model")
        old = {t["id"]: t for t in group.templates or []}
        previous = list(old)
        positional = not any(child.id for child in body.templates)
        seen = set()
        children = []
        for position, child in enumerate(body.templates):
            key = child.id
            if key and key not in old:
                # Only the create endpoint accepts a builtin as the seed.
                if not isinstance(body, GroupCreate) or key not in {"wiki", *(t["id"] for t in builtin_templates())}:
                    raise ValueError("Template does not belong to this group")
                key = None
            if not key:
                # Once a client carries IDs, an unbound child is a new item,
                # even if it takes the position or name of a previous one.
                key = previous[position] if positional and position < len(previous) else uuid4().hex
            if child.kind == "empty" and old.get(key, {}).get("kind") != "empty":
                raise ValueError("An empty template cannot be added")
            if key in seen:
                raise ValueError("Duplicate template ID")
            seen.add(key)
            children.append({**child.model_dump(), "id": key, "config": {"kind": child.kind, **child.config}})
        group.scope = "dataset" if children[0]["kind"] == "wiki" else "file"
        group.templates = children
    db.add(group)
    try:
        await db.flush()
        result = render_group(group, await default_model(db, tenant))
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if getattr(exc.orig, "sqlstate", None) == "23505":
            raise ValueError("Duplicated compilation template group name") from exc
        raise
    return result
