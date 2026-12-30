"""Request contract shared by REST dataset search and its service, plus the
search-mode contract that chats store and retrieval consumes."""

import math
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Discriminator, Field, field_validator, model_validator

from api.db.model_contract import ModelID
from api.utils.pagination_utils import REST_API_MAX_PAGE_SIZE, validate_pagination
from api.utils.reference_metadata import ReferenceMetadata
from common.constants import DEFAULT_FUSION_WEIGHTS


class SparseSearchMode(BaseModel):
    type: Literal["sparse"] = "sparse"


class DenseSearchMode(BaseModel):
    type: Literal["dense"] = "dense"


class HybridSearchMode(BaseModel):
    type: Literal["hybrid"] = "hybrid"
    weight_dense: float = Field(default=0.7, ge=0, le=1)
    weight_sparse: float = Field(default=0.3, ge=0, le=1)

    @model_validator(mode="after")
    def normalize_weights(self) -> "HybridSearchMode":
        total = self.weight_dense + self.weight_sparse
        if total == 0:
            raise ValueError("At least one search weight must be positive")
        if abs(total - 1) > 0.001:
            self.weight_dense /= total
            self.weight_sparse /= total
        return self


class FusionSearchMode(BaseModel):
    type: Literal["fusion"] = "fusion"
    weights: str = Field(default=DEFAULT_FUSION_WEIGHTS, description="Comma-separated sparse,dense weights; finite and nonnegative, with a positive sum. Normalized before retrieval.")

    @model_validator(mode="after")
    def validate_weights(self) -> "FusionSearchMode":
        parts = self.weights.split(",")
        if len(parts) != 2:
            raise ValueError("weights must contain exactly two comma-separated values")
        sparse, dense = (float(part.strip()) for part in parts)
        total = sparse + dense
        if not all(math.isfinite(value) and value >= 0 for value in (sparse, dense)) or not math.isfinite(total) or total <= 0:
            raise ValueError("weights must be finite, nonnegative and have a positive sum")
        self.weights = f"{sparse / total:g},{dense / total:g}"
        return self


SearchMode = Annotated[SparseSearchMode | DenseSearchMode | HybridSearchMode | FusionSearchMode, Discriminator("type")]


class _SearchModeValue(BaseModel):
    search_mode: SearchMode


def normalize_search_mode(value: object) -> dict[str, Any] | None:
    """Validate a search mode and return the keyed form retrieval consumes.

    REST callers send the documented ``{"type": "hybrid", "weight_dense": ...}``
    shape, while the legacy dialog route stores ``{"hybrid": {...}}``. Both
    become ``{"hybrid": {...}}`` so writes, stored chats and retrieval share
    one contract. Anything else raises ``ValueError`` (pydantic's
    ``ValidationError`` included).
    """
    if value is None or value == {}:
        return None
    if not isinstance(value, dict):
        raise ValueError("search_mode must be an object")
    if "type" not in value:
        if len(value) != 1:
            raise ValueError("search_mode must select exactly one mode")
        mode, params = next(iter(value.items()))
        if not isinstance(params, dict):
            raise ValueError("search_mode parameters must be an object")
        value = {**params, "type": mode}
    data = _SearchModeValue.model_validate({"search_mode": value}).search_mode.model_dump()
    return {data.pop("type"): data}


def search_mode_response(value: object) -> object:
    """Present a stored search mode in the documented ``{"type": ...}`` shape.

    Unrecognized stored values are returned unchanged instead of being hidden.
    """
    try:
        keyed = normalize_search_mode(value)
    except ValueError:
        return value
    if keyed is None:
        return None
    mode, params = next(iter(keyed.items()))
    return {"type": mode, **params}


class SearchDatasetRequest(BaseModel):
    reference_metadata: ReferenceMetadata | None = None
    question: str = Field(min_length=1)
    # Local multi-dataset consumers retain one retrieval, ranking and pagination.
    # When supplied, the path dataset must be part of this complete selection.
    dataset_ids: list[str] | None = Field(default=None, min_length=1)
    doc_ids: list[str] | None = None
    page: int = Field(default=1, ge=1, strict=True)
    size: int = Field(default=30, ge=1, le=REST_API_MAX_PAGE_SIZE, strict=True)
    top_k: int = Field(default=1024, ge=1)
    similarity_threshold: float = Field(default=0, ge=0, le=1)
    vector_similarity_weight: float = Field(default=0.3, ge=0, le=1)
    use_kg: bool = False
    toc_enhance: bool = False
    rerank_id: str | None = None
    tenant_rerank_id: ModelID | None = None
    highlight: bool = False
    keyword: bool = False
    search_mode: SearchMode | None = Field(
        default=None, description="Defaults to dense vector retrieval. Sparse uses full text; hybrid and fusion combine independent text and vector candidates with the selected weights."
    )
    cross_languages: list[str] | None = None
    search_id: str | None = None
    meta_data_filter: dict[str, Any] | None = None

    @field_validator("similarity_threshold", "vector_similarity_weight", mode="before")
    @classmethod
    def validate_similarity_number(cls, value: Any) -> Any:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
            raise ValueError("similarity weights must be finite numbers")
        return value

    @model_validator(mode="after")
    def validate_search(self) -> "SearchDatasetRequest":
        validate_pagination(self.page, self.size)
        self.question = self.question.strip()
        if not self.question:
            raise ValueError("question cannot be blank")
        return self

    def get_search_mode_dict(self) -> dict[str, Any] | None:
        if self.search_mode is None:
            return None
        values = self.search_mode.model_dump()
        return {values.pop("type"): values}


class SearchDatasetsRequest(SearchDatasetRequest):
    dataset_ids: list[str] = Field(min_length=1)


SEARCH_CONFIG_FIELDS = frozenset(
    {"similarity_threshold", "vector_similarity_weight", "top_k", "use_kg", "toc_enhance", "cross_languages", "rerank_id", "tenant_rerank_id", "keyword", "doc_ids", "search_mode"}
)


def validate_search_config(config: Any) -> dict[str, Any]:
    """Validate partial saved settings without discarding other application keys."""
    if config is None:
        return {}
    if not isinstance(config, dict):
        raise ValueError("search_config must be a JSON object")
    values = {key: value for key, value in config.items() if key in SEARCH_CONFIG_FIELDS}
    if "search_mode" in values:
        values["search_mode"] = search_mode_response(values["search_mode"])
    normalized = SearchDatasetRequest.model_validate({**values, "question": "validation"})
    if "kb_ids" in config and (not isinstance(config["kb_ids"], list) or any(not isinstance(item, str) or not item for item in config["kb_ids"])):
        raise ValueError("kb_ids must be an array of dataset identifiers")
    return {**config, **normalized.model_dump(exclude_unset=True, exclude={"question"})}


def saved_search_mode(config: dict[str, Any]) -> dict[str, Any]:
    """The search-app slider weights lexical and vector candidates together."""
    if config.get("search_mode") is not None:
        return normalize_search_mode(config["search_mode"]) or {"dense": {}}
    weight = config.get("vector_similarity_weight", 0.3)
    return {"hybrid": {"weight_sparse": 1 - weight, "weight_dense": weight}}
