"""Decode the same private Google Cloud instance for chat, vision and video."""

import base64
import json
import re
from typing import Any


def vertex_credentials(key: str) -> tuple[str, str, Any]:
    from google.oauth2 import service_account

    try:
        envelope = json.loads(key)
        project = envelope["google_project_id"].strip()
        region = envelope.get("google_region", "")
        if not project or not isinstance(region, str) or not re.fullmatch(r"[a-zA-Z0-9-]*", region.strip()):
            raise ValueError
        # Settings sends the JSON text. Existing instances can hold Base64 JSON.
        raw = envelope["google_service_account_key"].strip()
        if raw.startswith("{"):
            info = json.loads(raw)
            if not info:
                raise ValueError
        else:
            info = json.loads(base64.b64decode("".join(raw.split()), validate=True))
            # Only the old, explicitly encoded empty object/null selects ADC.
            if info is None or info == {}:
                return project, region, None
        if not isinstance(info, dict):
            raise ValueError
        credentials = service_account.Credentials.from_service_account_info(info, scopes=["https://www.googleapis.com/auth/cloud-platform"])
        return project, region, credentials
    except Exception:
        # JSON, PEM and SDK diagnostics can contain parts of the credential.
        raise ValueError("Invalid Google Cloud project, region or service account credentials") from None


def vertex_request_error(error: Exception) -> RuntimeError:
    """Preserve status for retry classification without exposing SDK response bodies."""
    code = getattr(error, "code", None)
    if not isinstance(code, int):
        code = getattr(error, "status_code", None)
    suffix = f" (HTTP {int(code)})" if isinstance(code, int) and 400 <= code <= 599 else ""
    return RuntimeError("Vertex AI request failed" + suffix)
