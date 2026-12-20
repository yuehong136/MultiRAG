"""The model list and the private gallery must agree before a paid job is reserved."""

import re
from dataclasses import asdict, dataclass
from io import BytesIO
from typing import Any

from PIL import Image

from api.db.services import seedream
from common.image_providers import MODELS, ImageRequestError, InputImage
from common.image_selection import validate_image_parameters
from core.llm.image_generation import Base, OpenAIImage, VolcEngineImage


@dataclass(frozen=True, slots=True)
class SizeLimits:
    presets: tuple[str, ...]
    min_pixels: int
    max_pixels: int
    max_ratio: int
    step: int = 1
    max_edge: int | None = None

    def accepts(self, size: str) -> bool:
        if size in self.presets:
            return True
        match = re.fullmatch(r"([1-9][0-9]{1,4})x([1-9][0-9]{1,4})", size)
        if not match:
            return False
        w, h = map(int, match.groups())
        return self.min_pixels <= w * h <= self.max_pixels and max(w, h) <= self.max_ratio * min(w, h) and (self.max_edge is None or max(w, h) <= self.max_edge) and w % self.step == h % self.step == 0


@dataclass(frozen=True, slots=True)
class ReferenceLimits:
    mime_types: tuple[str, ...] = ("image/png", "image/jpeg", "image/webp")
    max_bytes: int = 30 * 1024 * 1024
    min_pixels: int = 196
    max_pixels: int = 36_000_000
    min_edge: int = 15
    max_ratio: float = 16.0

    def accepts(self, image: InputImage, *, alpha: bool) -> bool:
        # File names and upload MIME labels are not authoritative. input_images
        # has already checked the signature under the current owner's access.
        if image.mime_type not in self.mime_types or len(image.data) > self.max_bytes:
            return False
        try:
            with Image.open(BytesIO(image.data), formats=("JPEG", "PNG", "WEBP")) as bitmap:
                w, h = bitmap.size
                return (
                    min(w, h) >= self.min_edge
                    and self.min_pixels <= w * h <= self.max_pixels
                    and max(w, h) <= self.max_ratio * min(w, h)
                    and (not alpha or "A" in bitmap.getbands() or "transparency" in bitmap.info)
                )
        except (OSError, ValueError, SyntaxError, TypeError, Image.DecompressionBombError):
            return False


@dataclass(frozen=True, slots=True)
class LayerLimits:
    max_outputs: int
    default_max_outputs: int
    sizes: tuple[str, ...] = ("1K", "1.5K", "2K", "auto")
    reference: ReferenceLimits = ReferenceLimits(mime_types=("image/png", "image/jpeg"), min_pixels=512 * 512)


@dataclass(frozen=True, slots=True)
class ImageCapabilities:
    parameters: dict[str, dict[str, Any]]
    max_references: int
    size_limits: SizeLimits | None = None
    layer_limits: LayerLimits | None = None
    transparent_requires_reference: bool = False
    reference_limits: ReferenceLimits | None = None
    layout_background: bool = False
    edit_modes: tuple[str, ...] = ()

    def describe(self, driver: type[Base] | None) -> dict[str, Any]:
        enabled = driver if self.parameters or self.max_references else None
        return {
            "parameters": self.parameters,
            "max_references": self.max_references,
            "per_request": [key for key in enabled.PER_REQUEST if key in self.parameters] if enabled else [],
            "per_request_unless": [key for key in enabled.PER_REQUEST_UNLESS if key in self.parameters] if enabled else [],
            **({"mask_encoding": enabled.MASK_ENCODING} if enabled and enabled.MASK_ENCODING else {}),
            **({"size_limits": asdict(self.size_limits)} if self.size_limits else {}),
            **({"edit_modes": list(self.edit_modes)} if self.edit_modes else {}),
            **({"layout_background": True} if self.layout_background else {}),
            **({"layer_limits": asdict(self.layer_limits)} if self.layer_limits else {}),
            **({"reference_limits": asdict(self.reference_limits)} if self.reference_limits else {}),
            **({"transparent_requires_reference": True} if self.transparent_requires_reference else {}),
        }

    def validate(self, params: dict[str, Any], references: int) -> None:
        validate_image_parameters(self.parameters, params)
        size = params.get("size")
        if params.get("layer_decomposition"):
            if not self.layer_limits or "background" in params or (size is not None and size not in self.layer_limits.sizes):
                raise ImageRequestError("invalid_parameters")
        elif "layer_decomposition_options" in params or (self.size_limits and size is not None and not self.size_limits.accepts(size)):
            raise ImageRequestError("invalid_parameters")
        if self.transparent_requires_reference and params.get("background") == "transparent" and (references != 1 or params.get("output_format") != "png"):
            raise ImageRequestError("invalid_parameters")

    def accepts_inputs(self, params: dict[str, Any], inputs: list[InputImage]) -> bool:
        rule = self.layer_limits.reference if self.layer_limits and params.get("layer_decomposition") else self.reference_limits
        if rule is None:
            return True
        alpha = self.transparent_requires_reference and params.get("background") == "transparent"
        return all(rule.accepts(image, alpha=alpha) for image in inputs)


def _ark(model: str) -> ImageCapabilities:
    # https://docs.volcengine.com/docs/ark/image-generation-tutorial?lang=zh
    params = VolcEngineImage.PARAMETERS.copy()
    presets = ("1K", "1.5K", "2K")
    if model == seedream.V55:
        return ImageCapabilities(params, 10, SizeLimits(presets, 921600, 8294400, 16), LayerLimits(100, 30), reference_limits=ReferenceLimits(), layout_background=True, edit_modes=("whole",))

    # An endpoint alias does not identify the deployed model or opt in to multi-output billing.
    if model not in seedream.MODELS:
        common = {key: params[key] for key in ("seed", "watermark")}
        common["size"] = {"type": "string", "examples": ["1K", "2K"]}
        return ImageCapabilities(common, 10)

    del params["layer_decomposition_options"]
    if model != seedream.FLASH:
        params["optimize_prompt_options"] = {"type": "object", "properties": {"mode": {"type": "string", "enum": ["standard", "fast"]}}}
    if model in seedream.V4:
        for key in ("background", "output_format", "safety_identifier", "layer_decomposition"):
            del params[key]
        presets = ("1K", "2K", "4K")
        params["size"] = {"type": "string", "examples": [*presets, "2048x2048", "2560x1440", "1440x2560", "3840x2160"]}
        return ImageCapabilities(params, 14, SizeLimits(presets, 921600, 16777216, 16), reference_limits=ReferenceLimits())

    params["size"] = {"type": "string", "examples": [*presets, "2048x2048", "2816x1584", "1584x2816", "2496x1664", "1664x2496"]}
    params["background"] = {"type": "string", "enum": ["transparent", "opaque"]}
    params["output_format"] = {"type": "string", "enum": ["png", "jpeg"]}
    return ImageCapabilities(params, 10, SizeLimits(presets, 921600, 4624220, 16), LayerLimits(17, 17), transparent_requires_reference=True, reference_limits=ReferenceLimits())


def image_capabilities(driver: type[Base] | None, model: str) -> ImageCapabilities:
    if driver is None:
        return ImageCapabilities({}, 0)
    provider = getattr(driver, "_FACTORY_NAME", "")
    if provider in MODELS and model != MODELS[provider]:
        # These native adapters only dispatch to a single concrete model.
        return ImageCapabilities({}, 0)
    if provider == "Kling":
        limits = ReferenceLimits(mime_types=("image/jpeg", "image/png"), max_bytes=20 * 1024 * 1024, min_edge=300, max_ratio=2.5)
        return ImageCapabilities(driver.PARAMETERS, driver.MAX_REFERENCES, reference_limits=limits)
    if driver is VolcEngineImage:
        return _ark(model)
    if driver is OpenAIImage and re.fullmatch(r"gpt-image-2\.[56]-(?:sunburst|flare)", model):
        # https://developers.openai.com/api/docs/guides/image-generation
        return ImageCapabilities(driver.PARAMETERS, driver.MAX_REFERENCES, SizeLimits(("auto",), 655360, 8294400, 3, 16, 3840), layout_background=True, edit_modes=("whole", "markup", "mask"))
    return ImageCapabilities(driver.PARAMETERS, driver.MAX_REFERENCES)
