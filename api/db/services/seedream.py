"""Exact mainland Ark revisions and display-only public quotes for missing image charges.

The reference is separate from the immutable USD ledger and never participates in a budget.
https://console.volcengine.com/ark/region%3Acn-beijing/docs/model-pricing (2026-12-19)
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from api.model_gateway.pricing import PriceTable
from api.model_gateway.usage import image_usage_from_payload

V55 = "doubao-seedream-5-5-261028"
PRO = "doubao-seedream-5-0-pro-260628"
FLASH = "doubao-seedream-5-0-flash-260915"
V4 = frozenset({"doubao-seedream-4-0-260415", "doubao-seedream-4-0-20260415"})
MODELS = frozenset({V55, PRO, FLASH, *V4})


@dataclass(slots=True)
class Estimate:
    requests: int = 0
    input_fen: int = 0
    output_fen: int = 0
    usd: Decimal | None = Decimal(0)

    def add(self, other: "Estimate") -> None:
        self.requests += other.requests
        self.input_fen += other.input_fen
        self.output_fen += other.output_fen
        # Never display a partial USD quote alongside the CNY quote for all these calls.
        self.usd = self.usd + other.usd if self.usd is not None and other.usd is not None else None

    def payload(self) -> dict[str, Any]:
        if not self.requests:
            return {}
        return {
            "estimate": {
                "requests": self.requests,
                "cost_usd": float(self.usd) if self.usd is not None else None,
                "cost_cny": (self.input_fen + self.output_fen) / 100,
                "input_cny": self.input_fen / 100,
                "output_cny": self.output_fen / 100,
            }
        }


def quote(table: PriceTable, *, model: str, operation: str, inputs: int, outputs: int, billed: Any, sizes: Any, requests: int = 1) -> Estimate | None:
    """One group of identical usage facts. The two currencies have independent sources."""
    if model not in MODELS or not 0 <= inputs <= 100 or type(billed) is not int or not 1 <= billed <= 100 or billed != outputs:
        return None
    layers = operation == "layers"
    if operation not in {"generate", "edit", "layers"} or (layers and model in V4):
        return None
    pixels: tuple[int, ...] = ()
    if isinstance(sizes, list) and len(sizes) == billed:
        pixels = image_usage_from_payload({"data": [{"size": size} for size in sizes]}).image_pixels
    if model in {V55, PRO} and len(pixels) != billed:
        # A missing or broken size cannot be assigned a public tier after the fact.
        return None
    if model == V55:
        if max(pixels) > 8_300_000:
            return None
        given = inputs * 5
        made = sum(13 if p <= 2_610_000 else 23 if p <= 4_630_000 else 52 for p in pixels)
    elif model == PRO:
        given = max(inputs - 1, 0) * 2
        made = sum(1 if p <= 2_610_000 else 2 for p in pixels) * (15 if layers else 30)
    else:
        given, made = 0, billed * (12 if model == FLASH else 20)

    price = table.lookup("VolcEngine", model)
    usd = None
    if price is not None and price.images is not None:
        usd = price.cost(None, None, input_images=inputs, generated_images=billed, image_pixels=pixels, layer_decomposition=layers)
    return Estimate(requests, given * requests, made * requests, usd * requests if usd is not None else None)
