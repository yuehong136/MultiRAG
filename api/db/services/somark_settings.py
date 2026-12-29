"""Allowlisted SoMark model options, separate from connection credentials."""

import json
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

from api.db.model_contract import SOMARK_FORMATS, SOMARK_SWITCHES


def validate_options(provider: str, capabilities: Sequence[str], extra: Mapping[str, object]) -> None:
    if provider == "SoMark":
        if list(capabilities) != ["ocr"] or extra.get("is_tools") or extra.get("thinking"):
            raise ValueError("SoMark supports OCR only")
    elif any(name.startswith("somark_") for name in extra):
        raise ValueError("SoMark options require a SoMark model")


def validate_connection(endpoint: str, key: str, *, stored: bool = False) -> None:
    """An explicit destination is required before choosing a cloud or private parser."""
    target = urlsplit(endpoint)
    host = (target.hostname or "").lower().rstrip(".")
    if target.scheme not in {"http", "https"} or not host or target.username or target.password or target.query or target.fragment:
        raise ValueError("Invalid SoMark endpoint")
    if not stored and key.lstrip().startswith(("{", "[")):
        raise ValueError("Enter a raw SoMark API key")
    if any(host == suffix or host.endswith("." + suffix) for suffix in ("somark.cn", "somark.ai")):
        legacy = _envelope(key, strict=True)
        token = legacy.get("somark_api_key") or legacy.get("SOMARK_API_KEY") or legacy.get("api_key")
        if not isinstance(token, str) or not token.strip():
            raise ValueError("SoMark cloud requires an API key")


def _envelope(credential: str, *, strict: bool = False) -> dict[str, Any]:
    if credential.lstrip().startswith("{"):
        try:
            obj = json.loads(credential)
        except ValueError as exc:
            if strict:
                raise ValueError("Invalid SoMark configuration") from exc
            return {}
        nested = obj.get("api_key")
        return nested if isinstance(nested, dict) else obj
    return {"somark_api_key": credential} if credential else {}


def somark_options(credential: str, extra: Mapping[str, object]) -> dict[str, bool | str]:
    """Read legacy instance defaults first. Explicit model values take precedence."""
    result: dict[str, bool | str] = {}
    legacy = _envelope(credential)
    for name, allowed in SOMARK_FORMATS.items():
        value = extra.get(name, legacy.get(name, legacy.get(name.upper())))
        if isinstance(value, str) and value in allowed:
            result[name] = value
    for name in SOMARK_SWITCHES:
        value = extra.get(name, legacy.get(name, legacy.get(name.upper())))
        if isinstance(value, bool):
            result[name] = value
        elif name not in extra and isinstance(value, (int, str)):
            # Environment imports and older UI clients encoded switches as strings or 0/1.
            normalized = str(value).strip().lower()
            if normalized in {"1", "0", "true", "false", "yes", "no", "on", "off"}:
                result[name] = normalized in {"1", "true", "yes", "on"}
    return result


def public_model_extra(provider: str, credential: str, extra: Mapping[str, object]) -> dict[str, bool | str]:
    verify = extra.get("verify")
    result: dict[str, bool | str] = {"verify": verify if isinstance(verify, str) and verify in {"success", "fail"} else "unknown"}
    for field in ("is_tools", "thinking"):
        if isinstance(value := extra.get(field), bool):
            result[field] = value
    if provider == "SoMark":
        result.update(somark_options(credential, extra))
    return result


def parser_credential(credential: str, endpoint: str, extra: Mapping[str, object]) -> str:
    """Build the private invocation payload without mutating the stored credential."""
    options = somark_options("", extra)
    if not options:
        return credential
    payload = {**_envelope(credential, strict=True), **options}
    if endpoint:
        payload["somark_base_url"] = endpoint
    return json.dumps(payload, ensure_ascii=False)
