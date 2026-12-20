"""Image generation as an Agent tool.

The model writes a prompt and, to edit or work from existing images, names them by file ID, as LibreChat's
image tools take ``image_ids``. Each image made is kept as a runtime file of the user the run belongs to, so
it has a file ID of its own: the model gets that ID and a short note, never the image bytes, and the user
gets the image through ``_ARTIFACTS``, which the Agent turns into an image link in its answer.

The image model's own parameters come from two places. What the tool's configuration sets holds for every
call. Of the rest, the model decides those the driver calls per-request (size, quality, background for
OpenAI) from what the user asked for, as LibreChat's image tools let it; this is the "a value, or leave it
to the model" of OpenAI's hosted ``image_generation`` tool.

A call may make several images that belong together, such as the layers Seedream splits an image into. What
the provider said about each (its size, its place among the layers, the text on it) goes to the model with
the file IDs, and with each image to whatever reads the tool's ``images`` output.
"""

import asyncio
import json
import logging
import re
from abc import ABC
from functools import cached_property
from typing import Any

from agent.tools.base import ToolBase, ToolMeta, ToolParamBase, current_tool_call
from api.db.db_models import db_connection
from api.db.joint_services.tenant_model_service import get_model_config_by_type_and_name
from api.db.services.file_service import FileService, RuntimeAttachmentError
from api.db.services.image_assets import EXTENSIONS, input_images, runtime_image_url, selection, store_runtime_image
from api.db.services.image_capabilities import ImageCapabilities, image_capabilities
from api.db.services.image_usage_service import ImageUsageContext
from api.db.services.llm_service import LLMBundle
from common.constants import LLMType
from common.exceptions import ToolError
from common.image_selection import validate_image_parameters
from core.llm import ImageGenerationModel
from core.llm.image_generation import ImageRefusedError, ImageRequestError, ImageResult, InputImage

__all__ = ["ImageGeneration", "ImageGenerationParam", "runtime_image_url", "runtime_images_context", "store_runtime_image"]

_FILE_ID = re.compile(r"[0-9a-f]{32}")
_PIXELS = re.compile(r"[1-9]\d*x[1-9]\d*")
# What the chat model reads when the provider's safety system refuses. Left with the provider's own error it
# rewords the prompt and calls again, a second wait that mostly ends the same way; OpenAI's guidance for a
# blocked request is to tell the user, not to retry.
_REFUSED = (
    "No image was made: the image provider's safety system refused this request. Do not call this tool again for it, "
    "with this prompt or a reworded one. Tell the user the request was refused and that they can describe the image differently."
)


def _set_values(params: dict[str, Any]) -> dict[str, Any]:
    kept: dict[str, Any] = {}
    for name, value in params.items():
        if isinstance(value, dict):
            value = _set_values(value)
        if value not in ("", None, {}):
            kept[name] = value
    return kept


async def runtime_images_context(owner_id: str, file_refs: Any) -> str:
    """What to tell the model about the images attached to this turn, so it can name them in ``image_ids``."""
    ids = [ref["id"] for ref in file_refs or [] if isinstance(ref, dict) and isinstance(ref.get("id"), str) and _FILE_ID.fullmatch(ref["id"])]
    if not ids:
        return ""
    try:
        files = await FileService.resolve_runtime_uploads(owner_id, ids)
    except RuntimeAttachmentError:
        return ""
    lines = [f"- {file['id']} ({file['name']})" for file in files if file["mime_type"] in EXTENSIONS]
    if not lines:
        return ""
    return "Images attached to the user's latest message, by file ID:\n" + "\n".join(lines)


class ImageGenerationParam(ToolParamBase):
    def __init__(self) -> None:
        self.meta: ToolMeta = {
            "name": "image_generation",
            "displayName": "Image generation",
            "displayDescription": "Create or edit images using an image generation model.",
            "description": (
                "Generate images from a text description, or edit existing images. "
                "To edit an image or to work from reference images, pass their file IDs in image_ids. "
                "The images are shown to the user automatically: do not repeat their links or IDs in your answer."
            ),
            "parameters": {
                "prompt": {
                    "type": "string",
                    "description": "A full description of the wanted image, or of the change to make to the images in image_ids. Keep the user's own wording for text that must appear in the image.",
                    "default": "{sys.query}",
                    "required": True,
                },
                "image_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "File IDs of the images to edit or to work from: 32 lowercase hexadecimal characters each. "
                        "An image this tool made has its ID in the tool's result and in its link, /api/v1/documents/runtime/<file ID>/image. "
                        "Leave out to generate from the prompt alone."
                    ),
                    "default": [],
                    "required": False,
                },
            },
        }
        super().__init__()
        self.llm_id = ""
        # The image model's own parameters (size, quality, background, ...) for every call, sent as given.
        self.params: dict[str, Any] = {}
        self.outputs = {"images": {"value": [], "type": "Array<Object>"}}

    def check(self) -> None:
        if not isinstance(self.params, dict):
            raise ValueError("Image generation params must be an object")

    def fixed_params(self) -> dict[str, Any]:
        """The parameters this configuration sets; a form leaves an unset one empty, also inside a group of options."""
        return _set_values(self.params)

    def get_input_form(self) -> dict[str, dict]:
        return {"prompt": {"name": "Prompt", "type": "line"}}


class ImageGeneration(ToolBase, ABC):
    component_name = "ImageGeneration"
    _param: ImageGenerationParam

    def _owner_id(self) -> str:
        owner_id = self._canvas.artifact_owner_id
        if not owner_id:
            raise ToolError("No image owner for this run", code="not_configured")
        return owner_id

    def _tenant_id(self) -> str:
        tenant_id = self._canvas.get_tenant_id()
        if not tenant_id:
            raise ToolError("No model tenant for this run", code="not_configured")
        return tenant_id

    async def tool_context(self) -> str:
        """Per-run context for the Agent's system prompt, as LibreChat's ``toolContextMap`` gives its image tools."""
        return await runtime_images_context(self._owner_id(), getattr(self._canvas, "globals", {}).get("sys.file_refs"))

    def _resolve_image_model(self) -> tuple[str, str]:
        with db_connection() as db:
            config = get_model_config_by_type_and_name(db, self._tenant_id(), LLMType.IMAGE_GENERATION.value, self._param.llm_id)
            return config["llm_factory"], config["llm_name"]

    @cached_property
    def _image_identity(self) -> tuple[str, str]:
        try:
            return self._resolve_image_model()
        except (LookupError, ValueError):
            # Without a usable model there is nothing to choose; the call itself reports the model.
            return "", ""

    @cached_property
    def _driver(self) -> Any:
        return ImageGenerationModel.get(self._image_identity[0])

    @cached_property
    def _image_spec(self) -> ImageCapabilities:
        return image_capabilities(self._driver, self._image_identity[1])

    @cached_property
    def _request_parameters(self) -> dict[str, dict[str, Any]]:
        """The driver's per-request parameters this tool's configuration leaves unset: the chat model decides them."""
        if self._driver is None:
            return {}
        offered = self._driver.request_parameters(self._param.fixed_params())
        return {key: self._image_spec.parameters[key] for key in offered if key in self._image_spec.parameters}

    @cached_property
    def _needs_prompt(self) -> bool:
        return self._driver.needs_prompt(self._param.fixed_params()) if self._driver is not None else True

    def get_meta(self) -> dict[str, Any]:
        meta = self._param.get_meta()
        function = meta["function"]
        if self._driver and self._driver.MASK_ENCODING:
            function["parameters"]["properties"]["mask_file_id"] = {
                "type": "string",
                "description": "Only for a selection supplied by the user. File ID of the transparent PNG mask for the first image. Omit the mask from image_ids.",
            }
        for name, schema in self._request_parameters.items():
            function["parameters"]["properties"][name] = {key: schema[key] for key in ("type", "description", "enum") if key in schema}
        if self._driver is not None and (note := self._driver.usage_note(self._param.fixed_params())):
            function["description"] = f"{function['description']} {note}"
        if not self._needs_prompt:
            function["parameters"]["required"].remove("prompt")
        return meta

    def expected_output(self, **arguments: Any) -> dict[str, Any]:
        """What a call is about to make, for the run's ``tool_call`` event: how many images and, when it is set, their size.

        A client holds a place of that shape while the image is made, as LibreChat sizes its placeholder from
        the requested ``size`` and LobeHub lays its tiles out from the count and the aspect ratio.
        """
        chosen = {name: arguments[name] for name in self._request_parameters if arguments.get(name) not in ("", None)}
        params = {**chosen, **self._param.fixed_params()}
        try:
            count = max(int(params.get("n") or 1), 1)
        except (TypeError, ValueError):
            count = 1
        expected: dict[str, Any] = {"type": "image", "count": count}
        # "auto" leaves the size to the image model: there is no shape to hold a place for.
        if isinstance(size := params.get("size"), str) and _PIXELS.fullmatch(size):
            expected["size"] = size
        return expected

    def _load_model(self) -> LLMBundle:
        if not self._param.llm_id:
            raise ToolError("No image generation model is selected for this tool", code="not_configured")
        tenant_id = self._tenant_id()
        with db_connection() as db:
            # Resolve on every call, so a disabled or foreign registration cannot be used.
            config = get_model_config_by_type_and_name(db, tenant_id, LLMType.IMAGE_GENERATION.value, self._param.llm_id)
            bundle = LLMBundle(db, tenant_id, config)
            bundle.db = None
            return bundle

    async def _input_images(self, image_ids: Any) -> list[InputImage]:
        if isinstance(image_ids, str):
            image_ids = [image_ids]
        if not image_ids:
            return []
        if not isinstance(image_ids, list) or not all(isinstance(file_id, str) and _FILE_ID.fullmatch(file_id) for file_id in image_ids):
            raise ToolError("image_ids must be file IDs of 32 lowercase hexadecimal characters", code="invalid_arguments")
        try:
            return await input_images(self._owner_id(), image_ids)
        except RuntimeAttachmentError as error:
            raise ToolError(str(error), code="invalid_arguments") from None

    async def _invoke_async(self, **kwargs: Any) -> str:
        if self.check_if_canceled("ImageGeneration processing"):
            return ""
        owner_id = self._owner_id()
        prompt = str(kwargs.get("prompt") or "").strip()
        if not prompt and self._needs_prompt:
            raise ToolError("prompt is required", code="invalid_arguments")
        chosen = {name: kwargs[name] for name in self._request_parameters if kwargs.get(name) not in ("", None)}
        fixed = self._param.fixed_params()
        if self._driver:
            # Match the builder's model-specific parameter names and enums.
            # As before, let the provider explain a bad pixel size to the agent.
            try:
                validate_image_parameters(self._image_spec.parameters, {**chosen, **fixed})
            except ImageRequestError:
                raise ToolError("Invalid image generation parameters for this model.", code="invalid_arguments") from None
        images = await self._input_images(kwargs.get("image_ids"))
        if self._driver and len(images) > self._image_spec.max_references:
            raise ToolError("Too many reference images for this model.", code="invalid_arguments")
        if mask := kwargs.get("mask_file_id"):
            if not isinstance(mask, str) or not _FILE_ID.fullmatch(mask) or mask in (kwargs.get("image_ids") or []):
                raise ToolError("A selection requires a separate mask file ID.", code="invalid_arguments")
            try:
                chosen["mask"] = await selection(owner_id, images, mask, getattr(self._driver, "MASK_ENCODING", None))
            except RuntimeAttachmentError as error:
                raise ToolError(str(error), code="invalid_arguments") from None
        context = self._canvas.get_run_context()
        call = current_tool_call()
        usage = ImageUsageContext(
            actor_id=context.principal.platform_user_id if context and context.principal else None,
            source="agent",
            agent_id=getattr(self._canvas, "_id", None),
            run_id=self._canvas.task_id,
            tool_call_id=call.call_id if call else None,
        )
        bundle = await asyncio.to_thread(self._load_model)
        try:
            # What the image model is not given, it decides itself.
            result: ImageResult = await bundle.async_generate_image(prompt, images, usage_context=usage, **chosen, **fixed)
        except ImageRequestError as invalid:
            # The provider's own account of what the request got wrong: with it the model can ask again correctly.
            raise ToolError(f"The image provider did not accept the request: {invalid}", code="invalid_arguments") from invalid
        except ImageRefusedError as refused:
            logging.info("ImageGeneration refused by the provider's safety system stage=%s", refused.stage)
            if (call := current_tool_call()) is not None:
                # The provider's code for it; a client has its own words for the user under this code.
                call.error_code = "moderation_blocked"
                call.error = str(refused)
            return _REFUSED
        finally:
            await bundle.aclose()
        if self.check_if_canceled("ImageGeneration processing"):
            return ""
        # A run may call the tool more than once; every image of the run is shown.
        shown = self.output("_ARTIFACTS") or []
        origin = self._canvas.run_file_origin()
        made = [await asyncio.to_thread(store_runtime_image, owner_id, image.data, image.mime_type, f"image-{len(shown) + index}", origin) for index, image in enumerate(result.images, start=1)]
        for image in made:
            self._canvas.keep_run_file(image)
        self.set_output("_ARTIFACTS", [*shown, *made])
        described = {artifact["id"]: image.details for artifact, image in zip(made, result.images, strict=True) if image.details}
        self.set_output("images", [*(self.output("images") or []), *({**artifact, "details": described[artifact["id"]]} if artifact["id"] in described else artifact for artifact in made)])
        if (call := current_tool_call()) is not None:
            # The images go out with the call's result, before the model has written its answer around them.
            call.files.extend(made)
        ids = ", ".join(artifact["id"] for artifact in made)
        answer = f"{len(made)} image(s) {'edited' if images else 'generated'} and shown to the user. File ID(s): {ids}. Pass a file ID in image_ids to change that image."
        if described:
            answer += f" What the image provider said about each, by file ID: {json.dumps(described, ensure_ascii=False)}"
        return answer

    def thoughts(self) -> str:
        return "Drawing the image..."
