"""USD estimates for normalized native image results, shared by platform and gateway."""

import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

# Public standard rates, checked 2026-12-17. Sources and limitations in docs/references/image-usage.md.
_SINGAPORE = re.compile(r"(?:dashscope-intl|[a-z0-9-]+\.ap-southeast-1\.maas)\.aliyuncs\.com")


def _count(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value < 2**63 else None


def _gemini_cost(usage: Mapping[str, Any]) -> Decimal | None:
    # The driver includes thoughts in output_tokens, separately from candidate image and text counts.
    prompt, output = _count(usage.get("input_tokens")), _count(usage.get("output_tokens"))
    details = usage.get("output_tokens_details")
    if prompt is None or output is None or not isinstance(details, dict):
        return None
    if _count(usage.get("total_tokens", prompt + output)) != prompt + output:
        return None
    images = _count(details.get("image_tokens"))
    text = _count(details.get("text_tokens", 0))
    thoughts = _count(details.get("reasoning_tokens", 0))
    if not images or text is None or thoughts is None or images + text + thoughts != output:
        return None
    return (prompt * Decimal("1.50") + (text + thoughts) * Decimal("7.50") + images * Decimal("30")) / 1_000_000


def native_image_cost(factory: str, model: str, usage: Mapping[str, Any], *, base_url: str | None = None) -> Decimal | None:
    """Only call on the native driver's final ImageResult. Never trust generic upstream cost fields."""
    # A new driver model must not silently inherit its predecessor's prices.
    if (factory, model) == ("BFL", "flux-3.1-image"):
        # get_result.cost is settled credits, not the submission's estimate or a USD amount.
        credits = usage.get("cost")
        if isinstance(credits, int | float) and not isinstance(credits, bool) and 0 <= credits < 1_000_000:
            return Decimal(str(credits)) * Decimal("0.01")
    elif (factory, model) == ("Gemini", "gemini-nano-banana-3"):
        return _gemini_cost(usage)
    elif (factory, model) == ("Tongyi-Qianwen", "wan2.7-image-pro") and base_url:
        # Do not convert a Beijing CNY contract or guess which region a custom proxy targets.
        try:
            url = urlsplit(base_url)
            if url.scheme != "https" or url.username is not None or not _SINGAPORE.fullmatch(url.hostname or ""):
                return None
        except ValueError:
            return None
        count = _count(usage.get("image_count", usage.get("generated_images")))
        if count is not None:
            return Decimal("0.075") * count
    return None
