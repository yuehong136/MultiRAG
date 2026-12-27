"""Strict document update input and stable, feature-local error material."""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, StrictStr, field_validator, model_validator

from api.utils.document_parser_config import DocumentParserConfigPatch


def _reject_null(value: Any) -> Any:
    if isinstance(value, dict) and any(item is None for item in value.values()):
        raise ValueError("Document update fields cannot be null.")
    return value


class DocumentPipelineConfigPatch(DocumentParserConfigPatch):
    """Additional keys can only be parameter maps for the selected, authorized canvas."""

    model_config = ConfigDict(extra="allow")
    __pydantic_extra__: dict[str, dict[str, JsonValue]] = Field(init=False)


class DocumentUpdatePatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    name: Annotated[StrictStr | None, Field(min_length=1)] = None
    chunk_method: StrictStr | None = None
    pipeline_id: StrictStr | None = None
    parser_config: DocumentPipelineConfigPatch | None = None
    enabled: StrictBool | Annotated[int, Field(strict=True, ge=0, le=1)] | None = None
    meta_fields: dict[str, Any] | None = None
    chunk_count: Annotated[int | None, Field(strict=True, ge=0)] = None
    token_count: Annotated[int | None, Field(strict=True, ge=0)] = None
    progress: Annotated[float | None, Field(ge=0, le=1)] = None

    @model_validator(mode="before")
    @classmethod
    def reject_explicit_null(cls, value: Any) -> Any:
        value = _reject_null(value)
        config = value.get("parser_config") if isinstance(value, dict) else None
        if isinstance(config, dict):
            from api.utils.document_pipeline_validation import global_parser_keys

            for key in config.keys() - DocumentParserConfigPatch.model_fields.keys():
                params = config[key]
                if not key or key in global_parser_keys() or key in {"File", "ext", "__proto__", "constructor", "prototype"}:
                    raise ValueError("Reserved document pipeline key.")
                if not isinstance(params, dict) or not params or "outputs" in params:
                    raise ValueError("Expected editable pipeline parameters.")
        return value

    @field_validator("meta_fields")
    @classmethod
    def validate_metadata(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        import math

        if value is None:
            return value
        for item in value.values():
            items = item if isinstance(item, list) else [item]
            if any(type(element) not in {str, int, float, bool} or (isinstance(element, float) and not math.isfinite(element)) for element in items):
                raise ValueError("Document metadata must contain JSON scalars or scalar lists.")
        return value


class DocumentUpdateError(ValueError):
    """Safe explicit HTTP category and confirmed mutation outcome."""

    def __init__(
        self,
        message: str = "Document update failed.",
        *,
        status: int = 400,
        numeric_code: int = 102,
        code: str = "DOCUMENT_UPDATE_INVALID",
        outcome: Literal["unchanged", "unknown"] = "unchanged",
    ) -> None:
        super().__init__(message)
        self.status = status
        self.numeric_code = numeric_code
        self.code = code
        self.outcome = outcome
