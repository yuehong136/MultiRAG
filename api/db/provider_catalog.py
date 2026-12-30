"""Provider catalog identity, ordering and instance transport normalization."""

import json
import re
from typing import Any
from urllib.parse import urlsplit

from common import kling, settings
from core.llm import HUNYUAN_URLS
from core.llm.openrouter_auth import decode_openrouter_key
from core.llm.vertex_auth import vertex_credentials

HUAWEI_URLS = {
    "cn-southwest-2": "https://api.modelarts-maas.com",
    "ap-southeast-1": "https://api-ap-southeast-1.modelarts-maas.com",
}
STEPFUN_URLS = {
    "default": "https://api.stepfun.ai/v1",
    "china": "https://api.stepfun.com/v1",
    "plan": "https://api.stepfun.com/step_plan/v1",
}
TONGYI_URLS = {"cn": "https://dashscope.aliyuncs.com/compatible-mode/v1", "intl": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"}


def provider_urls(name: str) -> dict[str, str]:
    """Publish official regional endpoints without changing stored custom URLs."""
    if name == "StepFun":
        return dict(STEPFUN_URLS)
    if name == "Tencent Hunyuan":
        return dict(HUNYUAN_URLS)
    if name == "HuaweiCloud":
        return dict(HUAWEI_URLS)
    if name == "Tongyi-Qianwen":
        return dict(TONGYI_URLS)
    if name not in {"PaddleOCR", "SoMark", "Mistral OCR"}:
        return {}
    factory: dict[str, Any] = next((item for item in settings.FACTORY_LLM_INFOS if item["name"] == name), {})
    url = factory.get("url")
    return {"default": url} if isinstance(url, str) and url else {}


def public_factories() -> list[dict[str, Any]]:
    # This name supplies regional metadata; it has no independently registered driver.
    return [item for item in settings.FACTORY_LLM_INFOS if item["name"] not in {"siliconflow_intl", "FastEmbed"}]


def catalog_rank(value: object) -> int:
    try:
        return int(value) if isinstance(value, str) or type(value) is int else 500
    except ValueError:
        return 500


def provider_order(name: str) -> tuple[int, str]:
    factory: dict[str, Any] = next((item for item in settings.FACTORY_LLM_INFOS if item["name"] == name), {})
    return -catalog_rank(factory.get("rank")), name


def model_ranks() -> dict[tuple[str, str], int]:
    """Build once per inventory so regional and custom names cannot borrow another provider's rank."""
    return {(factory["name"], item["llm_name"]): catalog_rank(item.get("rank")) for factory in settings.FACTORY_LLM_INFOS for item in factory.get("llm", [])}


def regional_provider(provider: str, region: str) -> str:
    if provider == "StepFun" and region and region not in STEPFUN_URLS:
        raise ValueError("Unsupported StepFun region")
    if provider == "Tencent Hunyuan" and region and region not in HUNYUAN_URLS:
        raise ValueError("Unsupported Hunyuan region")
    if provider == "HuaweiCloud" and region not in {"", "default", *HUAWEI_URLS}:
        raise ValueError("Unsupported HuaweiCloud region")
    if provider == "Tongyi-Qianwen" and region not in {"", "default", "cn", "intl"}:
        raise ValueError("Unsupported Tongyi-Qianwen region")
    if provider != "SILICONFLOW":
        return provider
    if region not in {"", "default", "cn", "intl"}:
        raise ValueError("Unsupported SiliconFlow region")
    return "siliconflow_intl" if region == "intl" else provider


def catalog_regions(provider: str) -> tuple[str, ...]:
    """Regions whose preset lists differ. ``""`` is a provider's single list; Tongyi's regions share one."""
    return ("cn", "intl") if provider == "SILICONFLOW" else ("",)


def _openrouter_transport_key(key: str) -> str:
    """Use the same credential envelope for chat, vision and embeddings."""
    return json.dumps(decode_openrouter_key(key), ensure_ascii=False)


def _google_region(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9-]{1,128}", value.strip()):
        raise ValueError("Invalid Google Cloud region")
    region = value.strip()
    return region.lower() if region.lower() in {"eu", "us"} else region


def google_instance_patch(stored_key: str, *, region: str | None = None, api_key: str | None = None) -> tuple[str, str]:
    """Edit only the location and/or service account inside a server-owned envelope."""
    try:
        envelope = json.loads(stored_key)
        if not isinstance(envelope, dict) or not isinstance(envelope.get("google_project_id"), str) or not envelope["google_project_id"].strip():
            raise ValueError
        location = _google_region(envelope.get("google_region") if region is None else region)
        if region is not None:
            envelope["google_region"] = location
        if api_key is not None:
            envelope["google_service_account_key"] = api_key.strip()
            # A replacement must supply credentials, never switch to process defaults.
            if vertex_credentials(json.dumps(envelope))[2] is None:
                raise ValueError
        return json.dumps(envelope, ensure_ascii=False), location
    except (TypeError, ValueError, AttributeError):
        raise ValueError("Invalid Google Cloud connection settings") from None


def _normalize_provider_api_key(provider_name: str, api_key: str) -> str:
    # OpenAI-compatible clients require a nonempty token. Keep this sentinel
    # on the wire only so a keyless instance remains keyless in SQL and the UI.
    return "x" if provider_name == "VLLM" and not api_key else api_key


def provider_transport(provider: str, key: str, base_url: str, region: str, *, stored: bool = False) -> tuple[str, str, str]:
    key = _normalize_provider_api_key(provider, key)
    if provider == "Kling":
        kling.check_connection(key, base_url)
        if region not in ("", "cn", "default"):
            raise ValueError("Unsupported Kling region")
    if provider == "New API":
        from core.llm.new_api import connection

        if region not in {"", "default"}:
            raise ValueError("New API does not support regions")
        token, url = connection(key, base_url, rerank=True)
        return token, url, region
    if provider == "Google Cloud" and stored:
        # Older instances only carry the effective location inside the private key.
        try:
            region = _google_region(json.loads(key)["google_region"])
        except (ValueError, TypeError, KeyError):
            region = ""
        return key, base_url, region
    if provider == "StepFun":
        # Before regional selection the Python client defaulted to .com.
        # Preserve explicit endpoints and legacy region labels on existing proxies.
        if stored and base_url and region not in STEPFUN_URLS:
            return key, base_url, region
        regional_provider(provider, region)
        endpoint = STEPFUN_URLS[region or "china"]
        if base_url:
            target = urlsplit(base_url)
            if (target.hostname or "").rstrip(".") in {urlsplit(url).hostname for url in STEPFUN_URLS.values()}:
                # The subscription and China share a host but use separate credentials.
                official = urlsplit(endpoint)
                if (
                    target.scheme != official.scheme
                    or target.hostname != official.hostname
                    or target.port not in (None, 443)
                    or target.username is not None
                    or target.path.rstrip("/") != official.path
                    or "?" in base_url
                    or "#" in base_url
                ):
                    raise ValueError("StepFun base URL conflicts with region")
        return key, base_url or endpoint, region
    if provider == "Tencent Hunyuan":
        regional_provider(provider, region)
        endpoint = HUNYUAN_URLS[region or "default"]
        if base_url:
            host = urlsplit(base_url).hostname
            if any(host == urlsplit(url).hostname and url != endpoint for url in HUNYUAN_URLS.values()):
                raise ValueError("Hunyuan base URL conflicts with region")
        return key, base_url or endpoint, region
    if provider == "HuaweiCloud":
        regional_provider(provider, region)
        endpoint = HUAWEI_URLS.get(region, HUAWEI_URLS["cn-southwest-2"])
        if base_url and region in HUAWEI_URLS:
            host = urlsplit(base_url).hostname
            if host in {urlsplit(url).hostname for url in HUAWEI_URLS.values()} and host != urlsplit(endpoint).hostname:
                raise ValueError("HuaweiCloud base URL conflicts with region")
        return key, base_url or endpoint, region
    if provider == "Tongyi-Qianwen":
        regional_provider(provider, region)
        return key, base_url or TONGYI_URLS["intl" if region == "intl" else "cn"], region
    if provider == "OpenRouter":
        return _openrouter_transport_key(key), base_url, region
    if provider != "SILICONFLOW":
        return key, base_url, region
    try:
        envelope = json.loads(key)
    except (TypeError, ValueError):
        envelope = None
    if isinstance(envelope, dict):
        if not stored or set(envelope) - {"api_key", "source_fid", "is_tools"} or not isinstance(envelope.get("api_key"), str):
            raise ValueError("SiliconFlow requires a raw API key and separate region")
        key = envelope["api_key"]
        if not region and envelope.get("source_fid") == "siliconflow_intl":
            region = "intl"
    target = regional_provider(provider, region)
    expected = "api.siliconflow.com" if target == "siliconflow_intl" else "api.siliconflow.cn"
    if base_url:
        host = urlsplit(base_url).hostname
        if host in {"api.siliconflow.com", "api.siliconflow.cn"} and host != expected:
            raise ValueError("SiliconFlow base URL conflicts with region")
    else:
        base_url = f"https://{expected}/v1"
    return key, base_url, region


def normalize_model_transport(config: dict[str, Any]) -> dict[str, Any]:
    config = dict(config)
    if config.get("llm_factory") == "VLLM":
        config["api_key"] = _normalize_provider_api_key("VLLM", config.get("api_key") or "")
    if config.get("llm_factory") in {"Tongyi-Qianwen", "HuaweiCloud", "Tencent Hunyuan", "StepFun"}:
        key, base, region = provider_transport(config["llm_factory"], config.get("api_key") or "", config.get("api_base") or "", config.get("region") or "", stored=True)
        config.update(api_key=key, api_base=base, region=region)
    if config.get("llm_factory") == "OpenRouter":
        config["api_key"] = _openrouter_transport_key(config.get("api_key", ""))
    if config.get("llm_factory") == "SILICONFLOW":
        try:
            envelope = json.loads(config.get("api_key", ""))
        except (TypeError, ValueError):
            envelope = None
        if isinstance(envelope, dict) and "is_tools" in envelope:
            if type(envelope["is_tools"]) is not bool:
                raise ValueError("Stored is_tools must be a boolean")
            config.setdefault("is_tools", envelope["is_tools"])
        key, base, region = provider_transport("SILICONFLOW", config.get("api_key", ""), config.get("api_base", ""), config.get("region", ""), stored=True)
        config.update(api_key=key, api_base=base, region=region)
        config.pop("api_key_payload", None)
    return config
