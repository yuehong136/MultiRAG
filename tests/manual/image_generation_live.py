"""Live check of image generation inside the platform, against a real provider.

Not collected by pytest and not run by CI. It makes three real images at the provider's cheapest settings:
the connection check, one generation through the Agent tool, and one edit of that image by its file ID.
Nothing touches a database or the object store: the model is built from the environment and files are
kept in memory, read back through the service the image link is served by.

With VolcEngine it goes on to what Seedream adds: a size Ark does not accept (no image, the model is told
why), a transparent image whose size and background the call chose, and the first image split into layers
(up to four more images).

    IMAGE_GENERATION_LIVE_API_KEY=...  IMAGE_GENERATION_LIVE_MODEL=gpt-image-2.6-sunburst  \
        uv run python tests/manual/image_generation_live.py

Optional: IMAGE_GENERATION_LIVE_PROVIDER (default OpenAI; VolcEngine with a Seedream model),
IMAGE_GENERATION_LIVE_BASE_URL, IMAGE_GENERATION_LIVE_OUT (a directory to save the images in).
"""

import asyncio
import os
import sys
import time
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image

from agent.tools.image_generation import ImageGeneration, ImageGenerationParam
from api.db.model_contract import ModelRegistration
from api.db.services import document_image_service, llm_service
from api.db.services.provider_verification import verify_model
from api.db.services.tenant_llm_service import PreparedTenantLLM
from api.identity.principal import AuthenticatedActor, AuthenticationContext, AuthenticationSource, IdentityAssurance, TenantMembershipEvidence, build_principal_from_authenticated_actor
from common import resources
from core.llm import ImageGenerationModel

OWNER = "0" * 32


class _Storage:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def put(self, bucket: str, key: str, blob: bytes) -> bool:
        self.objects[(bucket, key)] = blob
        return True

    def get(self, bucket: str, key: str) -> bytes | None:
        return self.objects.get((bucket, key))

    get_bytes = get

    def obj_exist(self, bucket: str, key: str) -> bool:
        return (bucket, key) in self.objects

    def rm(self, bucket: str, key: str) -> bool:
        return self.objects.pop((bucket, key), None) is not None


async def main() -> int:
    key, model = os.environ.get("IMAGE_GENERATION_LIVE_API_KEY"), os.environ.get("IMAGE_GENERATION_LIVE_MODEL")
    if not key or not model:
        print("Set IMAGE_GENERATION_LIVE_API_KEY and IMAGE_GENERATION_LIVE_MODEL.")
        return 2
    provider = os.environ.get("IMAGE_GENERATION_LIVE_PROVIDER", "OpenAI")
    base_url = os.environ.get("IMAGE_GENERATION_LIVE_BASE_URL", "")
    out = os.environ.get("IMAGE_GENERATION_LIVE_OUT")
    params = dict(ImageGenerationModel[provider].PROBE_PARAMS)

    started = time.perf_counter()
    checked = await verify_model(provider, key, base_url, ModelRegistration(model_name=model, model_types=["image_generation"], max_tokens=32000))
    print(f"connection check: {checked} in {time.perf_counter() - started:.1f}s")

    resources._state["storage"] = _Storage()
    recorded: list[int] = []

    async def record(_model_id: str, used_tokens: int) -> bool:
        recorded.append(used_tokens)
        return True

    llm_service.TenantLLMService.increase_usage_by_id_async = record  # type: ignore[method-assign]

    async def record_attempt(**attempt: Any) -> None:
        print(f"image attempt: {attempt['operation']} {attempt['outcome']}")

    llm_service.record_image_usage = record_attempt
    config = {"id": "live", "llm_factory": provider, "llm_name": model, "api_key": key, "api_base": base_url, "model_type": "image_generation"}

    def configured(fixed: dict[str, Any]) -> ImageGeneration:
        """The tool as a builder set it: every one keeps its files with the same owner, so a file ID carries over."""
        made = object.__new__(ImageGeneration)
        made._id = "image"
        made._param = ImageGenerationParam()
        made._param.llm_id = "live"
        made._param.params = fixed
        made._canvas = SimpleNamespace(
            artifact_owner_id=OWNER,
            globals={"sys.file_refs": []},
            is_canceled=lambda: False,
            get_tenant_id=lambda: "live",
            keep_run_file=lambda _file: None,
            run_file_origin=lambda: None,
            task_id="live",
            get_run_context=lambda: None,
        )
        made._provider = lambda: provider  # type: ignore[method-assign]
        made._load_model = lambda: llm_service.LLMBundle.from_prepared(PreparedTenantLLM("live", config, None))  # type: ignore[method-assign]
        return made

    tool = configured(params)
    principal = build_principal_from_authenticated_actor(
        actor=AuthenticatedActor(platform_user_id=OWNER),
        membership=TenantMembershipEvidence(platform_user_id=OWNER, tenant_id=OWNER),
        authentication=AuthenticationContext(source=AuthenticationSource.WEB_SESSION, assurance=IdentityAssurance.AUTHENTICATED, validated_at=datetime.now(UTC)),
    )

    failed = False
    for step, arguments in (
        ("generate", {"prompt": "A red paper kite on a plain white background, flat illustration"}),
        ("edit", {"prompt": "Make the kite green and keep everything else the same", "image_ids": None}),
    ):
        if step == "edit":
            arguments["image_ids"] = [tool.output("_ARTIFACTS")[-1]["id"]]
        started = time.perf_counter()
        answer = await tool.invoke_async(**arguments)
        elapsed = time.perf_counter() - started
        if tool.error():
            print(f"{step}: FAILED in {elapsed:.1f}s: {answer}")
            failed = True
            break
        artifact = tool.output("_ARTIFACTS")[-1]
        shown = await document_image_service.read_runtime_image(principal, artifact["id"])
        print(f"{step}: {elapsed:.1f}s, tokens {recorded[-1] if recorded else None}, {shown.media_type}, {len(shown.data)} bytes, link {artifact['url']}")
        print(f"  the model reads: {answer}")
        if out:
            target = Path(out) / f"{step}.{artifact['name'].rsplit('.', 1)[-1]}"
            target.write_bytes(shown.data)
            print(f"  saved {target}")
    if provider == "VolcEngine" and not failed:
        failed = not await seedream(configured, tool.output("_ARTIFACTS")[0]["id"], principal, out)
    print("result:", "FAILED" if failed else "OK")
    return 1 if failed else 0


async def seedream(configured: Any, first_image: str, principal: Any, out: str | None) -> bool:
    """What Seedream adds to a generation, each through the tool as a chat model would call it."""
    free = configured({})
    print(f"the model may decide: {sorted(set(free.get_meta()['function']['parameters']['properties']) - {'prompt', 'image_ids'})}")
    answer = await free.invoke_async(prompt="A red paper kite", size="640x480")
    told = bool(free.error()) and "did not accept the request" in answer and "Request id" not in answer
    print(f"a size Ark does not accept: {'told to the model' if told else 'NOT told'}: {answer}")

    # Run outside a model's call, a tool keeps the error of its last run: the next call gets a tool of its own.
    free = configured({})
    started = time.perf_counter()
    answer = await free.invoke_async(prompt="A red paper kite, nothing else", size="1K", background="transparent")
    clear = False
    if not free.error():
        shown = await document_image_service.read_runtime_image(principal, free.output("_ARTIFACTS")[-1]["id"])
        picture = Image.open(BytesIO(shown.data))
        clear = picture.mode == "RGBA" and picture.getextrema()[3][0] == 0
        print(f"transparent: {time.perf_counter() - started:.1f}s, {shown.media_type} {picture.size} {picture.mode}, has clear pixels: {clear}")
        if out:
            (Path(out) / "transparent.png").write_bytes(shown.data)
    print(f"  the model reads: {answer}")

    layers = configured({"layer_decomposition": True, "layer_decomposition_options": {"max_images": 4, "text_recognition": True}, "size": "1K"})
    function = layers.get_meta()["function"]
    print(f"a tool set to split layers leaves the model: {sorted(set(function['parameters']['properties']) - {'prompt', 'image_ids'})}; it is told: ...{function['description'][-90:]}")
    started = time.perf_counter()
    answer = await layers.invoke_async(prompt="", image_ids=[first_image])
    split = layers.output("images") or []
    described = [image.get("details", {}) for image in split]
    print(f"layers: {time.perf_counter() - started:.1f}s, {len(split)} image(s), z_index {[details.get('z_index') for details in described]}, sizes {[details.get('size') for details in described]}")
    print(f"  the model reads: {answer}")
    for index, image in enumerate(split):
        if out:
            shown = await document_image_service.read_runtime_image(principal, image["id"])
            (Path(out) / f"layer-{index}.{image['name'].rsplit('.', 1)[-1]}").write_bytes(shown.data)
    return told and clear and not layers.error() and len(split) >= 2 and described[0].get("z_index") == 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
