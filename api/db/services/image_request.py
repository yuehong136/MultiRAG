"""Validated, replay-safe user requests for the shared drawing and chat surface."""

import hashlib
import json
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from api.db.services.image_capabilities import image_capabilities
from api.media.artwork_protocol import ArtworkContext, RequestId
from api.media.artwork_protocol import ImageId as ImageId
from common.image_providers import ImageRequestError, validate_options
from core.llm.image_generation import Base


class ImageGenerationError(Exception):
    def __init__(self, code: str, status: int = 422) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


class GenerationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    request_id: RequestId
    source: Literal["chat", "studio"] = "studio"
    model_id: ImageId
    prompt: str = Field(default="", max_length=32000)
    params: dict[str, Any] = Field(default_factory=dict, max_length=64)
    image_ids: list[ImageId] = Field(default_factory=list, max_length=16)
    mask_file_id: ImageId | None = None
    chat_id: ImageId | None = None
    session_id: ImageId | None = None
    artwork_context: ArtworkContext | None = None

    @model_validator(mode="after")
    def check_references(self) -> Self:
        if bool(self.chat_id) != bool(self.session_id) or (self.chat_id and self.source != "chat"):
            raise ValueError("Only a chat request may include a chat and session together.")
        if len(set(self.image_ids)) != len(self.image_ids):
            raise ValueError("Duplicate reference images.")
        if self.mask_file_id and (not self.image_ids or self.mask_file_id in self.image_ids):
            raise ValueError("A selection needs a separate base image.")
        if context := self.artwork_context:
            if self.source != "studio" or [item.file_id for item in context.inputs] != self.image_ids:
                raise ValueError("artwork_context.inputs")
            if (context.operation == "mask") != bool(self.mask_file_id) or (context.operation == "split") != (self.params.get("layer_decomposition") is True):
                raise ValueError("artwork_context.operation")
        self.prompt = self.prompt.strip()
        encoded = json.dumps(self.params, allow_nan=False, ensure_ascii=False)
        if len(encoded.encode()) > 16384 or r"\u0000" in encoded or "\x00" in self.prompt:
            raise ValueError("Invalid image request.")
        return self

    @property
    def fingerprint(self) -> str:
        payload = self.model_dump()
        if self.artwork_context is None:
            del payload["artwork_context"]
        data = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(data).hexdigest()

    def check_model(self, driver: type[Base], model: str) -> None:
        caps = image_capabilities(driver, model)
        if not caps.max_references and not caps.parameters:
            raise ImageGenerationError("model_unavailable", 404)
        try:
            caps.validate(self.params, len(self.image_ids))
        except ImageRequestError as exc:
            raise ImageGenerationError("invalid_parameters") from exc
        if not self.prompt and driver.needs_prompt(self.params):
            raise ImageGenerationError("prompt_required")
        if self.mask_file_id and not driver.MASK_ENCODING:
            raise ImageGenerationError("mask_unsupported")
        if self.params.get("layer_decomposition") and len(self.image_ids) != 1:
            raise ImageGenerationError("single_reference_required")
        if len(self.image_ids) > caps.max_references:
            raise ImageGenerationError("too_many_references")
        if self.params.get("background") == "transparent" and self.params.get("output_format") == "jpeg":
            raise ImageGenerationError("invalid_parameters")
        try:
            validate_options(getattr(driver, "_FACTORY_NAME", ""), self.prompt, len(self.image_ids), self.mask_file_id is not None, self.params)
        except ImageRequestError as exc:
            raise ImageGenerationError("invalid_parameters") from exc
