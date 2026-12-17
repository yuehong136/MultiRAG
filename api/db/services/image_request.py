"""Validated, replay-safe user requests for the shared drawing and chat surface."""

import hashlib
import json
from typing import Annotated, Any, Literal, Self

from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.llm.image_generation import Base

ImageId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]


class ImageGenerationError(Exception):
    def __init__(self, code: str, status: int = 422) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


def _closed(schema: dict[str, Any]) -> dict[str, Any]:
    """Do not pass arbitrary SDK options, credentials or transport overrides."""
    if schema.get("type") == "object":
        return {**schema, "properties": {k: _closed(v) for k, v in schema.get("properties", {}).items()}, "additionalProperties": False}
    if schema.get("type") == "array":
        return {**schema, "items": _closed(schema["items"])}
    if schema.get("type") == "string":
        return {"maxLength": 1024, **schema}
    return schema


def validate_parameters(driver: type[Base], params: dict[str, Any]) -> None:
    specification = _closed({"type": "object", "properties": driver.PARAMETERS})
    if not Draft202012Validator(specification).is_valid(params):
        raise ImageGenerationError("invalid_parameters")


class GenerationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    request_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{8,96}$")
    source: Literal["chat", "studio"] = "studio"
    model_id: ImageId
    prompt: str = Field(default="", max_length=32000)
    params: dict[str, Any] = Field(default_factory=dict, max_length=64)
    image_ids: list[ImageId] = Field(default_factory=list, max_length=16)
    mask_file_id: ImageId | None = None
    chat_id: ImageId | None = None
    session_id: ImageId | None = None

    @model_validator(mode="after")
    def check_references(self) -> Self:
        if bool(self.chat_id) != bool(self.session_id) or (self.chat_id and self.source != "chat"):
            raise ValueError("Only a chat request may include a chat and session together.")
        if len(set(self.image_ids)) != len(self.image_ids):
            raise ValueError("Duplicate reference images.")
        if self.mask_file_id and (not self.image_ids or self.mask_file_id in self.image_ids):
            raise ValueError("A selection needs a separate base image.")
        self.prompt = self.prompt.strip()
        encoded = json.dumps(self.params, allow_nan=False, ensure_ascii=False)
        if len(encoded.encode()) > 16384 or r"\u0000" in encoded or "\x00" in self.prompt:
            raise ValueError("Invalid image request.")
        return self

    @property
    def fingerprint(self) -> str:
        data = json.dumps(self.model_dump(), sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(data).hexdigest()

    def check_model(self, driver: type[Base]) -> None:
        validate_parameters(driver, self.params)
        if not self.prompt and driver.needs_prompt(self.params):
            raise ImageGenerationError("prompt_required")
        if self.mask_file_id and not driver.MASK_ENCODING:
            raise ImageGenerationError("mask_unsupported")
        if self.params.get("layer_decomposition") and len(self.image_ids) != 1:
            raise ImageGenerationError("single_reference_required")
        if len(self.image_ids) > driver.MAX_REFERENCES:
            raise ImageGenerationError("too_many_references")
        if self.params.get("background") == "transparent" and self.params.get("output_format") == "jpeg":
            raise ImageGenerationError("invalid_parameters")
