"""Public provider-instance inputs, independent of application initialization."""

import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, StrictInt, StrictStr, field_validator, model_validator

from common.constants import canonical_model_type


def _capability(value: object) -> object:
    return canonical_model_type(value) if isinstance(value, str) else value


# Generation models are chosen per call and have no tenant default.
DefaultModelType = Annotated[Literal["chat", "embedding", "rerank", "image2text", "speech2text", "tts", "ocr"], BeforeValidator(_capability)]
# ``image_generation`` is the name LiteLLM's cost map (``mode``) and OpenAI's hosted tool use for these models.
ModelType = Annotated[Literal["chat", "embedding", "rerank", "image2text", "speech2text", "tts", "ocr", "image_generation", "video_generation"], BeforeValidator(_capability)]
ModelStatus = Literal["active", "inactive"]
ModelID = Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{32}$")]
# The first seven are RAGFlow's capability bits. RAGFlow's Go implementation has since taken 128 (decision) and
# 256 (scoring) and has no image generation, so this local capability sits well above where upstream is growing.
MODEL_TYPE_BITS = {"chat": 1, "embedding": 2, "speech2text": 4, "image2text": 8, "rerank": 16, "tts": 32, "ocr": 64, "image_generation": 1 << 16, "video_generation": 1 << 17}
DEFAULT_MODEL_FIELDS = {"chat": "llm_id", "embedding": "embd_id", "rerank": "rerank_id", "image2text": "img2txt_id", "speech2text": "asr_id", "tts": "tts_id", "ocr": "ocr_id"}


class ModelInput(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class ProviderInput(ModelInput):
    provider_name: StrictStr = Field(min_length=1, max_length=128)


SOMARK_FORMATS = {
    "somark_image_format": ("url", "base64", "none"),
    "somark_formula_format": ("latex", "mathml", "ascii"),
    "somark_table_format": ("html", "markdown", "image"),
    "somark_cs_format": ("image",),
}
SOMARK_SWITCHES = (
    "somark_enable_text_cross_page",
    "somark_enable_table_cross_page",
    "somark_enable_title_level_recognition",
    "somark_enable_inline_image",
    "somark_enable_table_image",
    "somark_enable_image_understanding",
    "somark_keep_header_footer",
)


def _validate_model_options(value: dict[str, bool | str]) -> dict[str, bool | str]:
    for key, option in value.items():
        if key in SOMARK_FORMATS:
            if option not in SOMARK_FORMATS[key]:
                raise ValueError("Invalid SoMark format")
        elif key not in ("is_tools", "thinking", *SOMARK_SWITCHES) or not isinstance(option, bool):
            raise ValueError("Invalid model option")
    return value


ModelOptions = Annotated[dict[str, StrictBool | StrictStr], AfterValidator(_validate_model_options)]


class ModelRegistration(ModelInput):
    model_name: StrictStr = Field(min_length=1, max_length=128)
    model_types: list[ModelType] = Field(min_length=1, max_length=len(MODEL_TYPE_BITS))
    max_tokens: StrictInt = Field(ge=0, le=2147483647)
    is_tools: StrictBool = False
    extra: ModelOptions = Field(default_factory=dict, exclude_if=lambda value: not value)

    @model_validator(mode="after")
    def valid_model(self) -> "ModelRegistration":
        if "is_tools" in self.extra and self.extra["is_tools"] != self.is_tools:
            raise ValueError("Conflicting tool capability")
        if self.model_name != self.model_name.strip() or not self.model_name.isprintable():
            raise ValueError("Invalid model name")
        if len(self.model_types) != len(set(self.model_types)):
            raise ValueError("Duplicate model capability")
        return self


class DiscoveryInput(ModelInput):
    api_key: StrictStr = Field(default="", repr=False, max_length=16384)
    base_url: StrictStr = Field(default="", max_length=2048)
    region: StrictStr = Field(default="", max_length=128)


class CatalogPreset(ModelRegistration):
    """Read-only preset. Registrations use max_tokens for their configurable context."""

    max_tokens: StrictInt = Field(ge=0, le=2147483647, serialization_alias="context_length")
    max_output: StrictInt | None = Field(default=None, ge=0, le=2147483647, exclude_if=lambda value: value is None)


class DiscoveredModel(ModelRegistration):
    max_output: StrictInt | None = Field(default=None, ge=0, le=2147483647, exclude_if=lambda value: value is None)
    features: list[Literal["is_tools", "thinking"]] = Field(default_factory=list)
    display_name: StrictStr
    source: Literal["static", "remote"]


class ModelImportInput(ModelInput):
    version: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    remote: StrictBool
    models: list[ModelRegistration] = Field(min_length=1, max_length=2000)

    @field_validator("models")
    @classmethod
    def validate_selection(cls, models: list[ModelRegistration]) -> list[ModelRegistration]:
        if len(models) != len({model.model_name for model in models}):
            raise ValueError("Duplicate model selection")
        if any(model.extra.keys() & {"thinking", "is_tools"} for model in models):
            raise ValueError("Catalog features cannot be supplied as model options")
        return models


class ConnectionCandidate(ModelInput):
    api_key: StrictStr = Field(default="", repr=False, description="May be omitted for VLLM only.")
    base_url: StrictStr = Field(default="", max_length=2048)
    region: StrictStr = Field(default="", max_length=128)
    model_ids: list[StrictStr] | None = None
    custom_model: ModelRegistration | None = None
    custom_models: list[ModelRegistration] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def valid_custom_models(self) -> "ConnectionCandidate":
        if self.custom_model is not None and self.custom_models:
            raise ValueError("Use one custom model selection field")
        names = [model.model_name for model in self.custom_models]
        if len(names) != len(set(names)):
            raise ValueError("Duplicate custom model identity")
        return self

    @field_validator("model_ids")
    @classmethod
    def distinct_models(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and (len(value) != len(set(value)) or any(not name or name != name.strip() for name in value)):
            raise ValueError("Model names must be distinct and nonempty")
        return value

    @field_validator("base_url")
    @classmethod
    def valid_url(cls, value: str) -> str:
        if not value:
            return value
        parsed = urlsplit(value)
        if value != value.strip() or parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.fragment or any(ord(char) < 32 for char in value):
            raise ValueError("Invalid base URL")
        return value


def validate_instance_name(value: str) -> str:
    if value != value.strip() or value in {".", ".."} or any(char in value for char in "@/") or not value.isprintable():
        raise ValueError("Invalid instance name")
    return value


InstanceName = Annotated[StrictStr, Field(min_length=1, max_length=128), AfterValidator(validate_instance_name)]


class AddModelInput(ModelInput):
    """A single registration may be saved before its capabilities are known."""

    model_name: StrictStr = Field(min_length=1, max_length=128)
    model_types: list[ModelType] = Field(alias="model_type", default_factory=list, max_length=len(MODEL_TYPE_BITS))
    max_tokens: StrictInt = Field(ge=0, le=2147483647)
    extra: ModelOptions = Field(default_factory=dict)

    @field_validator("model_types", mode="before")
    @classmethod
    def recognized_capabilities(cls, value: object) -> object:
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            return value
        return [item for item in value if canonical_model_type(item) in MODEL_TYPE_BITS]

    @model_validator(mode="after")
    def validate_registration(self) -> "AddModelInput":
        if self.model_name != self.model_name.strip() or not self.model_name.isprintable():
            raise ValueError("Invalid model name")
        if len(self.model_types) != len(set(self.model_types)):
            raise ValueError("Duplicate model capability")
        return self

    @property
    def is_tools(self) -> bool:
        return self.extra.get("is_tools") is True


class InstanceModelInput(ModelInput):
    model_name: StrictStr = Field(min_length=1, max_length=128)
    model_type: list[ModelType] = Field(min_length=1, max_length=len(MODEL_TYPE_BITS))
    max_tokens: StrictInt = Field(ge=0, le=2147483647)
    extra: ModelOptions = Field(default_factory=dict)

    def registration(self) -> ModelRegistration:
        return ModelRegistration(model_name=self.model_name, model_types=self.model_type, max_tokens=self.max_tokens, is_tools=self.extra.get("is_tools") is True, extra=self.extra)


def _validate_inventory(models: list[InstanceModelInput] | None) -> None:
    if models is None:
        return
    names = {item.registration().model_name for item in models}
    if len(names) != len(models):
        raise ValueError("Duplicate instance model")


class InstanceInput(ConnectionCandidate):
    model_info: list[InstanceModelInput] | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def exclusive_inventory(self) -> "InstanceInput":
        if self.model_info is not None and (self.model_ids is not None or self.custom_model or self.custom_models):
            raise ValueError("Use only one inventory format")
        _validate_inventory(self.model_info)
        return self

    instance_name: InstanceName


class InstancePatch(ModelInput):
    model_info: list[InstanceModelInput] | None = Field(default=None, max_length=100)
    verify: StrictBool = True
    instance_name: InstanceName | None = None
    api_key: StrictStr | None = Field(default=None, repr=False)
    clear_api_key: StrictBool = False
    base_url: StrictStr | None = Field(default=None, max_length=2048)
    region: StrictStr | None = Field(default=None, max_length=128)
    status: ModelStatus | None = None

    @model_validator(mode="after")
    def valid_patch(self) -> "InstancePatch":
        _validate_inventory(self.model_info)
        if not self.model_fields_set - {"verify"}:
            raise ValueError("At least one field is required")
        if self.clear_api_key and self.api_key:
            raise ValueError("Cannot replace and clear the API key together")
        if any(getattr(self, key) is None for key in self.model_fields_set - {"clear_api_key"}):
            raise ValueError("Omit unchanged fields instead of sending null")
        if self.base_url is not None:
            ConnectionCandidate.valid_url(self.base_url)
        return self


class InstanceModelTypesInput(ModelInput):
    model_name: list[Annotated[StrictStr, Field(min_length=1, max_length=128)]] = Field(min_length=1, max_length=100)
    model_type: list[ModelType] = Field(min_length=1, max_length=len(MODEL_TYPE_BITS))

    @model_validator(mode="after")
    def distinct_values(self) -> "InstanceModelTypesInput":
        if len(self.model_name) != len(set(self.model_name)):
            raise ValueError("Duplicate model name")
        if len(self.model_type) != len(set(self.model_type)):
            raise ValueError("Duplicate model capability")
        return self


class ModelPatch(ModelInput):
    model_id: ModelID | None = None
    status: ModelStatus | None = None
    model_type: list[ModelType] | None = Field(default=None, min_length=1, max_length=len(MODEL_TYPE_BITS))
    max_tokens: StrictInt | None = Field(default=None, ge=0, le=2147483647)
    extra: ModelOptions | None = None

    @model_validator(mode="after")
    def valid_patch(self) -> "ModelPatch":
        fields = self.model_fields_set - {"model_id"}
        if not fields or any(getattr(self, field) is None for field in fields):
            raise ValueError("Supply at least one non-null model update")
        if self.model_type is not None and len(self.model_type) != len(set(self.model_type)):
            raise ValueError("Duplicate model capability")
        return self


class DropModelsInput(ModelInput):
    model_name: Annotated[list[Annotated[StrictStr, Field(min_length=1, max_length=128)]], Field(min_length=1, max_length=100)]


class DropInstancesInput(ModelInput):
    instances: Annotated[list[Annotated[StrictStr, Field(min_length=1, max_length=128)]], Field(min_length=1, max_length=100)]


class DefaultModelInput(ModelInput):
    model_type: DefaultModelType
    model_id: ModelID | Literal[""] = ""
    model_provider: StrictStr = Field(default="", min_length=1, max_length=128)
    model_instance: StrictStr = Field(default="", min_length=1, max_length=128)
    model_name: StrictStr = Field(default="", min_length=1, max_length=128)

    @model_validator(mode="after")
    def validate_selection(self) -> "DefaultModelInput":
        names = (self.model_provider, self.model_instance, self.model_name)
        if any("@" in value for value in (self.model_provider, self.model_instance)) or any(value != value.strip() or not value.isprintable() for value in names):
            raise ValueError("Invalid model selection")
        if not self.model_id and any(names) and not all(names):
            raise ValueError("Specify provider, instance and model name together")
        return self


def parse_model_id(value: object) -> str | None:
    """Return a canonical, opaque RAGFlow model ID."""
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) else None
