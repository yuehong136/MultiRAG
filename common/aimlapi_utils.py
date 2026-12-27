"""Scope AIMLAPI attribution to the operator's endpoints and one device grant."""

import os
import re
from dataclasses import dataclass
from typing import Any

from common.url_utils import ensure_api_version

DEFAULT_SOURCE = "agent/multirag"
_OFFICIAL = "https://api.aimlapi.com/v1"


@dataclass(frozen=True)
class AIMLAPIAttribution:
    source: str = DEFAULT_SOURCE
    partner_id: str = ""

    @classmethod
    def configured(cls) -> "AIMLAPIAttribution":
        source = os.getenv("AIMLAPI_SOURCE", "").strip() or DEFAULT_SOURCE
        partner = os.getenv("AIMLAPI_PARTNER_ID", "").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:+/-]{0,127}", source) or not re.fullmatch(r"[!-~]{0,256}", partner):
            raise ValueError("Invalid AIMLAPI attribution")
        return cls(source, partner)

    def headers(self) -> dict[str, str]:
        headers = {"X-AIMLAPI-Source": self.source}
        if self.partner_id:
            headers["X-AIMLAPI-Partner-ID"] = self.partner_id
        return headers


def model_headers(base_url: str) -> dict[str, str]:
    # A user-supplied address can point at a different tenant on a shared proxy.
    # Bind operator identifiers to the full configured prefix, not just the host.
    configured = ensure_api_version(os.getenv("AIMLAPI_API_URL") or _OFFICIAL)
    trusted = ensure_api_version(base_url) in {_OFFICIAL, configured}
    return (AIMLAPIAttribution.configured() if trusted else AIMLAPIAttribution()).headers()


def model_client_options(base_url: str, *, asynchronous: bool = False) -> dict[str, Any]:
    """Customize only the AIMLAPI client. Never follow a redirect with attribution."""
    from openai import DefaultAsyncHttpxClient, DefaultHttpxClient

    headers = model_headers(base_url)
    client = DefaultAsyncHttpxClient(follow_redirects=False) if asynchronous else DefaultHttpxClient(follow_redirects=False)
    return {"default_headers": headers, "http_client": client}
