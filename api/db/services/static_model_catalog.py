"""The read-only model catalog: every public provider preset, one row per model.

Rows are built from the provider presets, the same lists a provider's own catalog
shows, so a model any provider lists can be found here. Providers spell one model
differently (``glm-5.3``, ``zai-org/GLM-5.3``): the rows group spellings that share
a last path segment, ignoring case, and keep each provider's own entry. The shared
``configs/all_models.json`` adds specifications and may explicitly publish
read-only entries with no installable preset. Never load tenant bindings here.
"""

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, TypeAdapter

from api.db.provider_catalog import catalog_regions, provider_order, public_factories
from api.db.services.model_provider_service import catalog_entries, public_catalog
from common.file_utils import get_project_base_directory

Limit = Annotated[int, Field(strict=True, ge=0)]
# Specifications that only the shared file declares. Presets stay authoritative for
# names, capabilities, context and tool support.
SPEC_FIELDS = {"max_completion_tokens", "max_dimension", "dimensions", "max_documents", "max_chars", "thinking"}


class Thinking(BaseModel):
    default_value: StrictBool
    clear_thinking: StrictBool


class Tools(BaseModel):
    support: StrictBool


class CatalogEntry(BaseModel):
    # Only public metadata is projected, including inside nested objects.
    model_config = ConfigDict(hide_input_in_errors=True)

    name: StrictStr
    alias: list[StrictStr] = Field(default_factory=list)
    # Internal specs may record a name and aliases without claiming a capability.
    model_types: list[StrictStr]
    max_tokens: Limit | None = Field(default=None, serialization_alias="context_length")
    max_completion_tokens: Limit | None = Field(default=None, serialization_alias="max_output")
    max_dimension: Limit | None = None
    dimensions: list[Limit] | None = None
    max_documents: Limit | None = None
    max_chars: Limit | None = None
    thinking: Thinking | None = None
    tools: Tools | None = Field(default=None, exclude=True)
    public_spec: StrictBool = Field(default=False, exclude=True)


class ProviderOffer(BaseModel):
    """One provider's preset for a model, under the name that provider uses."""

    provider_name: str
    region: str
    model_name: str
    model_types: list[str]
    max_tokens: int = Field(serialization_alias="context_length")
    max_output: Limit | None = None
    is_tools: bool


class CatalogModel(CatalogEntry):
    model_types: list[StrictStr] = Field(min_length=1)
    is_tools: bool
    providers: list[ProviderOffer]


@lru_cache(maxsize=1)
def _load_specs() -> dict[str, CatalogEntry]:
    path = Path(get_project_base_directory("configs", "all_models.json"))
    rows = TypeAdapter(list[CatalogEntry]).validate_json(path.read_bytes())
    index: dict[str, CatalogEntry] = {}
    for row in rows:
        if row.public_spec and not row.model_types:
            raise ValueError("A public specification needs at least one capability")
        for name in (row.name, *row.alias):
            key = name.lower()
            if not name or name.strip() != name or key in index:
                raise ValueError("Invalid or ambiguous catalog identity")
            index[key] = row
    return index


def _offers() -> list[ProviderOffer]:
    offers: list[ProviderOffer] = []
    for factory in sorted(public_factories(), key=lambda item: provider_order(item["name"])):
        provider = factory["name"]
        for region in catalog_regions(provider):
            # Keep the order the presets are declared in, newest first, after merging repeated names.
            position: dict[str, int] = {}
            for index, (model, _raw) in enumerate(catalog_entries(provider, region)):
                position.setdefault(model.model_name, index)
            for model in sorted(public_catalog(provider, region), key=lambda item: position[item.model_name]):
                offers.append(ProviderOffer(provider_name=provider, region=region, **model.model_dump()))
    return offers


def _catalog() -> list[CatalogModel]:
    specs = _load_specs()
    groups: dict[str, list[ProviderOffer]] = {}
    for offer in _offers():
        groups.setdefault(offer.model_name.rsplit("/", 1)[-1].lower(), []).append(offer)
    rows: list[CatalogModel] = []
    for key, offers in groups.items():
        spellings: dict[str, str] = {}
        for offer in offers:
            spellings.setdefault(offer.model_name.lower(), offer.model_name)
        # The shortest spelling is usually the first-party ID; ties keep provider order.
        name = min(spellings.values(), key=len)
        spec = next((specs[lookup] for lookup in (*spellings, key) if lookup in specs), None)
        rows.append(
            CatalogModel(
                name=name,
                alias=[spelling for spelling in spellings.values() if spelling != name],
                model_types=list(dict.fromkeys(kind for offer in offers for kind in offer.model_types)),
                max_tokens=max(offer.max_tokens for offer in offers),
                is_tools=any(offer.is_tools for offer in offers),
                providers=offers,
                **(spec.model_dump(include=SPEC_FIELDS, exclude_none=True) if spec else {}),
            )
        )
    # Only explicitly public specifications without a provider preset are
    # browsable on their own. Never manufacture a registration or a credential.
    covered = {name.lower() for row in rows for name in (row.name, *row.alias)}
    for key, spec in specs.items():
        if not spec.public_spec or key != spec.name.lower():
            continue
        if any(name.lower() in covered for name in (spec.name, *spec.alias)):
            continue
        rows.append(CatalogModel(**spec.model_dump(), is_tools=bool(spec.tools and spec.tools.support), providers=[]))
    return rows


def list_all_models(page: int, size: int) -> tuple[list[dict[str, Any]], int]:
    rows = _catalog()
    selected = rows[page * size : (page + 1) * size] if size else rows
    return [row.model_dump(by_alias=True, exclude_none=True) for row in selected], len(rows)


def get_model_by_name_or_alias(name: str) -> dict[str, Any] | None:
    key = name.lower()
    row = next((row for row in _catalog() if key in {spelling.lower() for spelling in (row.name, *row.alias)}), None)
    return row.model_dump(by_alias=True, exclude_none=True) if row else None
