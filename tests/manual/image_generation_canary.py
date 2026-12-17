"""One paid generation per opted-in CI job. For interactive checks use image_generation_live.py."""

import asyncio
import json
import logging
import math
import os
import time
from collections.abc import Mapping
from io import BytesIO

from openai import APIConnectionError, APIStatusError, APITimeoutError
from PIL import Image

from common.image_providers import MODELS as NATIVE_MODELS
from common.image_providers import ImageProviderError
from core.llm import ImageGenerationModel
from core.llm.image_generation import ImageRefusedError, ImageRequestError, ImageResult

# Changes to the paid models, destinations or number of requests require a reviewed code change.
MODELS = {
    "OpenAI": "gpt-image-2.6-sunburst",
    "VolcEngine": "doubao-seedream-5-5-261028",
    "Gemini": NATIVE_MODELS["Gemini"],
    "BFL": NATIVE_MODELS["BFL"],
    "Tongyi-Qianwen": NATIVE_MODELS["Tongyi-Qianwen"],
}


def _authorized(env: Mapping[str, str]) -> bool:
    branch = env.get("IMAGE_CANARY_BRANCH")
    return (
        env.get("IMAGE_CANARY_ENABLED") == "1"
        and env.get("IMAGE_CANARY_PROVIDER_ENABLED") == "1"
        and env.get("GITHUB_ACTIONS") == "true"
        and env.get("GITHUB_EVENT_NAME") in {"schedule", "workflow_dispatch"}
        and env.get("GITHUB_REF_PROTECTED") == "true"
        and bool(branch)
        and env.get("GITHUB_REF") == f"refs/heads/{branch}"
    )


def _validate(provider: str, result: ImageResult) -> dict[str, int | float]:
    (image,) = result.images
    with Image.open(BytesIO(image.data), formats=["JPEG", "PNG", "WEBP"]) as picture:
        width, height = picture.size
        if provider == "OpenAI" and picture.size != (1024, 1024):
            raise ValueError("unexpected dimensions")
        # Seedream's minimum canvas up to the gateway's first price step (5% rounding per side).
        if provider == "VolcEngine" and not 921_600 <= width * height <= (1536 * 1.05) ** 2:
            raise ValueError("unexpected resolution for 1K")
        # A 1K/1MP preset can vary in shape. Reject tiny placeholders and higher resolution tiers.
        if provider in NATIVE_MODELS and not 512 * 1024 <= width * height < 2 * 1024**2:
            raise ValueError("unexpected native image resolution")
        picture.load()
    if provider in ("VolcEngine", "Tongyi-Qianwen", "BFL"):
        # Wan's normalized generated_images may fall back to the number of delivered files.
        count = result.usage.get("image_count" if provider == "Tongyi-Qianwen" else "generated_images")
        if type(count) is not int or count != 1:
            raise ValueError("invalid image usage")
        if provider == "Tongyi-Qianwen":
            return {"width": width, "height": height, "image_count": count}
        if provider == "BFL":
            # Only get_result reports settled credits. The submission estimate is not a charge.
            cost = result.usage.get("cost")
            if type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0:
                raise ValueError("missing settled credits")
            return {"width": width, "height": height, "credits": cost}
    if result.total_tokens <= 0:
        raise ValueError("missing token usage")
    return {"width": width, "height": height, "total_tokens": result.total_tokens}


async def main(env: Mapping[str, str]) -> int:
    if not _authorized(env):
        print("Image canary disabled or outside its protected default branch.")
        return 2
    provider = env.get("IMAGE_CANARY_PROVIDER", "")
    key = env.get("IMAGE_CANARY_KEY", "").strip()
    if provider not in MODELS or not key:
        print("Missing canary credential or unsupported provider.")
        return 2

    model = MODELS[provider]
    report: dict[str, str | int | float] = {"provider": provider, "model": model}
    started = time.monotonic()
    # Keep even SDK debug logs and provider errors out of the Actions log.
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        driver = ImageGenerationModel[provider](key, model, max_retries=0)
        params = dict(driver.PROBE_PARAMS)
        if provider == "OpenAI":
            params["n"] = 1
        async with driver.async_client, asyncio.timeout(310):
            result = await driver.async_generate("A plain blue square", **params)
        report.update(_validate(provider, result))
        status = "ok"
    except (TimeoutError, APITimeoutError):
        status = "timeout"
    except APIConnectionError:
        status = "connection"
    except APIStatusError as exc:
        status = f"http_{exc.status_code}"
    except ImageProviderError as exc:
        status = "timeout" if exc.status_code == 504 else f"provider_{exc.status_code}"
    except ImageRefusedError:
        status = "moderation"
    except ImageRequestError:
        status = "request_rejected"
    except (ValueError, OSError, Image.DecompressionBombError):
        status = "invalid_response"
    except Exception:
        status = "unexpected_error"
    finally:
        logging.disable(previous)
    print(json.dumps({**report, "status": status, "elapsed_ms": int((time.monotonic() - started) * 1000)}))
    return 0 if status == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(os.environ)))
