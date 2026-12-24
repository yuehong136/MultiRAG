"""Relay address rules, and their equivalence with the model drivers.

The gateway does not call ``core/llm``; it must nevertheless reach the same
address with the same model name as the driver of the same provider would.
"""

from typing import Any
from urllib.parse import urlsplit

import pytest

from api.model_gateway.catalog import (
    IMAGE_EDITS,
    IMAGE_GENERATION,
    RELAY_FACTORIES,
    VIDEO_GENERATION,
    ModelUnavailable,
    endpoints_of,
    image_endpoints,
    relay_types,
    takes_reference_images,
    upstream_from_config,
)
from common import image_providers
from common.url_utils import ensure_api_version
from common.video_protocol import VIDEO_MODELS

_BASE_URLS = ["http://models.internal:8000", "http://models.internal:8000/", "http://models.internal:8000/v1", "http://models.internal:8000/serving/v1/", "http://models.internal:8000/proxy"]
_OPENAI_BASE_URLS = ["", "https://api.openai.com/v1", "https://api.openai.com/v1/", "https://relay.internal/openai/v1", "https://relay.internal/custom"]
# OpenAI and Tongyi-Qianwen have their own rules and driver shapes, tested below; so has VolcEngine, whose image
# models alone are relayed.
_SELF_HOSTED = ["LM-Studio", "LocalAI", "OpenAI-API-Compatible", "VLLM", "Xinference"]
# Hosted OpenAI-protocol providers: some drivers use the stored base URL as it is, others add ``/v1`` to one without a version.
_MEDIA_ONLY = {"BFL", "Gemini", "Google Cloud", "Kling", "VolcEngine"}
_HOSTED = sorted(RELAY_FACTORIES - {"OpenAI", "Tongyi-Qianwen", *_MEDIA_ONLY, *_SELF_HOSTED})
_HOSTED_WITH_EMBEDDING = sorted(factory for factory in _HOSTED if "embedding" in relay_types(factory))
_HOSTED_BASE_URLS = ["", "https://relay.internal/vendor/v1", "https://relay.internal/vendor/v1/", "https://relay.internal/custom"]
# Providers whose driver strips the ``___<suffix>`` appended at registration time.
_CHAT_STRIPS_SUFFIX = {"VLLM", "OpenAI-API-Compatible"}
_EMBEDDING_STRIPS_SUFFIX = {"VLLM", "OpenAI-API-Compatible", "LocalAI"}


MODEL_ID = "a" * 32


def _config(factory: str, base_url: str, name: str = "served-model", key: str = "upstream-key") -> dict[str, str]:
    return {"llm_factory": factory, "api_base": base_url, "llm_name": name, "api_key": key}


def _driver_address(driver: object) -> tuple[str, str]:
    return str(driver.client.base_url).rstrip("/"), driver.model_name


def test_target_carries_versioned_root_and_endpoint_paths():
    target = upstream_from_config(_config("VLLM", "http://models.internal:8000/"), MODEL_ID)

    assert target.model_id == MODEL_ID
    assert target.base_url == "http://models.internal:8000/v1"
    assert target.endpoint_url("chat") == "http://models.internal:8000/v1/chat/completions"
    assert target.endpoint_url("embedding") == "http://models.internal:8000/v1/embeddings"


def test_registration_suffix_is_removed_from_the_model_name():
    assert upstream_from_config(_config("VLLM", "http://h/v1", "qwen___VLLM"), MODEL_ID).model_name == "qwen"


@pytest.mark.parametrize(("key", "expected"), [("upstream-key", "Bearer upstream-key"), ("", None), ("x", None)])
def test_placeholder_credentials_send_no_authorization(key, expected):
    assert upstream_from_config(_config("Xinference", "http://h", key=key), MODEL_ID).authorization() == expected


def test_credential_is_not_printed():
    assert "upstream-key" not in repr(upstream_from_config(_config("VLLM", "http://h"), MODEL_ID))


@pytest.mark.parametrize(
    ("config", "reason"),
    [
        (_config("Ollama", "http://models.internal:11434"), "provider_not_supported"),
        (_config("Unregistered", ""), "provider_not_supported"),
        # A native-only DashScope proxy has no OpenAI-compatible root to relay to.
        (_config("Tongyi-Qianwen", "https://dashscope-proxy.internal/api/v1"), "unsupported_base_url"),
        (_config("VLLM", ""), "missing_base_url"),
        (_config("VLLM", "http://h", name=""), "missing_model_name"),
        (_config("VLLM", "http://h", name="___VLLM"), "missing_model_name"),
    ],
)
def test_models_outside_the_relay_rules_are_unavailable(config, reason):
    with pytest.raises(ModelUnavailable) as raised:
        upstream_from_config(config, MODEL_ID)

    assert raised.value.reason == reason


@pytest.mark.parametrize("factory", _SELF_HOSTED)
@pytest.mark.parametrize("api_base", _BASE_URLS)
def test_chat_address_matches_the_chat_driver(factory, api_base):
    from core.llm import ChatModel

    driver = ChatModel[factory](key="upstream-key", model_name="served-model", base_url=api_base)
    target = upstream_from_config(_config(factory, api_base), MODEL_ID)

    assert (target.base_url, target.model_name) == _driver_address(driver)


@pytest.mark.parametrize("factory", _SELF_HOSTED)
@pytest.mark.parametrize("api_base", _BASE_URLS)
def test_embedding_address_matches_the_embedding_driver(factory, api_base):
    from core.llm import EmbeddingModel

    driver = EmbeddingModel[factory](key="upstream-key", model_name="served-model", base_url=api_base)
    target = upstream_from_config(_config(factory, api_base), MODEL_ID)

    assert (target.base_url, target.model_name) == _driver_address(driver)


@pytest.mark.parametrize("factory", sorted(_CHAT_STRIPS_SUFFIX))
def test_suffixed_chat_name_matches_the_chat_driver(factory):
    from core.llm import ChatModel

    name = f"served-model___{factory}"
    driver = ChatModel[factory](key="upstream-key", model_name=name, base_url="http://models.internal:8000")

    assert upstream_from_config(_config(factory, "http://models.internal:8000", name), MODEL_ID).model_name == driver.model_name == "served-model"


@pytest.mark.parametrize("factory", sorted(_EMBEDDING_STRIPS_SUFFIX))
def test_suffixed_embedding_name_matches_the_embedding_driver(factory):
    from core.llm import EmbeddingModel

    name = f"served-model___{factory}"
    driver = EmbeddingModel[factory](key="upstream-key", model_name=name, base_url="http://models.internal:8000")

    assert upstream_from_config(_config(factory, "http://models.internal:8000", name), MODEL_ID).model_name == driver.model_name == "served-model"


def test_openai_registration_without_base_url_uses_the_default_endpoint():
    target = upstream_from_config(_config("OpenAI", "", "gpt-served"), MODEL_ID)

    assert target.endpoint_url("chat") == "https://api.openai.com/v1/chat/completions"
    assert target.endpoint_url("embedding") == "https://api.openai.com/v1/embeddings"
    assert target.authorization() == "Bearer upstream-key"


@pytest.mark.parametrize("api_base", _OPENAI_BASE_URLS)
def test_openai_chat_address_matches_the_chat_driver(api_base):
    from core.llm import ChatModel

    driver = ChatModel["OpenAI"](key="upstream-key", model_name="gpt-served", base_url=api_base, provider="OpenAI")
    target = upstream_from_config(_config("OpenAI", api_base, "gpt-served"), MODEL_ID)

    # The driver hands this base to LiteLLM, which appends /chat/completions.
    assert (target.base_url, target.model_name) == (driver.base_url, driver.model_name.removeprefix(driver.prefix))
    assert driver.prefix == "openai/"


@pytest.mark.parametrize("api_base", _OPENAI_BASE_URLS)
def test_openai_embedding_address_matches_the_embedding_driver(api_base):
    from core.llm import EmbeddingModel

    driver = EmbeddingModel["OpenAI"](key="upstream-key", model_name="embedding-served", base_url=api_base)
    target = upstream_from_config(_config("OpenAI", api_base, "embedding-served"), MODEL_ID)

    assert (target.base_url, target.model_name) == _driver_address(driver)


# Tongyi-Qianwen: both capabilities are relayed to DashScope's OpenAI-compatible root.
_DASHSCOPE = "https://dashscope.aliyuncs.com"
_TONGYI_COMPATIBLE_BASE_URLS = [
    "",
    f"{_DASHSCOPE}/compatible-mode/v1",
    f"{_DASHSCOPE}/compatible-mode/v1/",
    "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
    "https://relay.internal/dashscope/compatible-mode/v1",
]
_TONGYI_NATIVE_BASE_URLS = [f"{_DASHSCOPE}/api/v1", "https://dashscope-intl.aliyuncs.com/api/v1/", "https://dashscope-us.aliyuncs.com/api/v1"]


@pytest.mark.parametrize(
    ("api_base", "root"),
    [
        ("", f"{_DASHSCOPE}/compatible-mode/v1"),
        (f"{_DASHSCOPE}/compatible-mode/v1/", f"{_DASHSCOPE}/compatible-mode/v1"),
        (_DASHSCOPE, f"{_DASHSCOPE}/compatible-mode/v1"),
        (f"{_DASHSCOPE}/api/v1", f"{_DASHSCOPE}/compatible-mode/v1"),
        ("https://dashscope-intl.aliyuncs.com/api/v1/", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"),
        ("https://dashscope-us.aliyuncs.com/api/v1", "https://dashscope-us.aliyuncs.com/compatible-mode/v1"),
        ("https://relay.internal/dashscope/compatible-mode/v1", "https://relay.internal/dashscope/compatible-mode/v1"),
    ],
)
def test_tongyi_registrations_relay_to_the_compatible_root(api_base, root):
    target = upstream_from_config(_config("Tongyi-Qianwen", api_base, "qwen-flash"), MODEL_ID)

    assert target.base_url == root
    assert target.endpoint_url("chat") == f"{root}/chat/completions"
    assert target.endpoint_url("embedding") == f"{root}/embeddings"
    assert target.model_name == "qwen-flash"


@pytest.mark.parametrize("api_base", _TONGYI_COMPATIBLE_BASE_URLS)
def test_tongyi_chat_address_matches_the_chat_driver(api_base):
    from core.llm import ChatModel

    driver = ChatModel["Tongyi-Qianwen"](key="upstream-key", model_name="qwen-flash", base_url=api_base, provider="Tongyi-Qianwen")
    target = upstream_from_config(_config("Tongyi-Qianwen", api_base, "qwen-flash"), MODEL_ID)

    # On a compatible root the driver speaks the OpenAI protocol through LiteLLM.
    assert driver.prefix == "openai/"
    assert (target.base_url, target.model_name) == (driver.base_url, driver.model_name.removeprefix(driver.prefix))


@pytest.mark.parametrize("api_base", _TONGYI_NATIVE_BASE_URLS)
def test_tongyi_native_chat_registration_is_relayed_on_the_same_host(api_base):
    from core.llm import ChatModel

    driver = ChatModel["Tongyi-Qianwen"](key="upstream-key", model_name="qwen-flash", base_url=api_base, provider="Tongyi-Qianwen")
    target = upstream_from_config(_config("Tongyi-Qianwen", api_base, "qwen-flash"), MODEL_ID)

    # The driver uses the native protocol here; the gateway uses the same host's compatible root.
    assert driver.prefix == "dashscope/"
    assert urlsplit(target.base_url).hostname == urlsplit(driver.base_url).hostname
    assert target.model_name == driver.model_name.removeprefix(driver.prefix)


@pytest.mark.parametrize("api_base", [*_TONGYI_COMPATIBLE_BASE_URLS[:4], _DASHSCOPE, *_TONGYI_NATIVE_BASE_URLS])
def test_tongyi_embedding_is_relayed_on_the_embedding_driver_host(api_base):
    from core.llm import EmbeddingModel

    driver = EmbeddingModel["Tongyi-Qianwen"](key="upstream-key", model_name="text-embedding-v4", base_url=api_base)
    target = upstream_from_config(_config("Tongyi-Qianwen", api_base, "text-embedding-v4"), MODEL_ID)

    # The driver calls the native API, by default on the SDK's own host.
    native = driver._dashscope_http_api_url or f"{_DASHSCOPE}/api/v1"
    assert urlsplit(target.base_url).hostname == urlsplit(native).hostname
    assert target.model_name == driver.model_name


def test_every_relayed_provider_is_covered_by_a_contract_test():
    assert set(_SELF_HOSTED) | set(_HOSTED) | {"OpenAI", "Tongyi-Qianwen"} | _MEDIA_ONLY == RELAY_FACTORIES
    assert len(_HOSTED) >= 20


@pytest.mark.parametrize("factory", _HOSTED)
@pytest.mark.parametrize("api_base", _HOSTED_BASE_URLS)
def test_hosted_chat_address_matches_the_chat_driver(factory, api_base):
    from core.llm import ChatModel

    driver = ChatModel[factory](key="upstream-key", model_name="served-model", base_url=api_base, provider=factory)
    target = upstream_from_config(_config(factory, api_base), MODEL_ID, "chat")

    if hasattr(driver, "prefix"):
        # LiteLLM appends /chat/completions to this base for every OpenAI-protocol provider.
        assert (target.base_url, target.model_name) == (driver.base_url, driver.model_name.removeprefix(driver.prefix))
    else:
        assert (target.base_url, target.model_name) == _driver_address(driver)
    assert target.authorization() == "Bearer upstream-key"


@pytest.mark.parametrize("factory", _HOSTED_WITH_EMBEDDING)
@pytest.mark.parametrize("api_base", _HOSTED_BASE_URLS)
def test_hosted_embedding_address_matches_the_embedding_driver(factory, api_base):
    from core.llm import EmbeddingModel

    driver = EmbeddingModel[factory](key="upstream-key", model_name="served-model", base_url=api_base)
    target = upstream_from_config(_config(factory, api_base), MODEL_ID, "embedding")

    assert (target.base_url, target.model_name) == _driver_address(driver)


# A vision model is a chat model registered under another name: a rule that relays no chat model, as VolcEngine's,
# says nothing about vision ones.
@pytest.mark.parametrize("factory", sorted(factory for factory in RELAY_FACTORIES if "chat" in relay_types(factory)))
def test_vision_registrations_are_relayed_exactly_where_a_vision_driver_exists(factory):
    from core.llm import CvModel

    assert ("image2text" in relay_types(factory)) == (factory in CvModel)


@pytest.mark.parametrize("factory", sorted(factory for factory in RELAY_FACTORIES if "image2text" in relay_types(factory)))
@pytest.mark.parametrize(
    "api_base", ["", "http://models.internal:8000", "http://models.internal:8000/", "http://models.internal:8000/v1", "http://models.internal:8000/serving/v1/", "http://models.internal:8000/proxy"]
)
def test_vision_address_matches_the_vision_driver(factory, api_base):
    from core.llm import CvModel

    try:
        target = upstream_from_config(_config(factory, api_base), MODEL_ID, "image2text")
    except ModelUnavailable:
        # Self-hosted servers have no default address; their drivers refuse or cannot call one either.
        assert factory in _SELF_HOSTED and api_base == ""
        return
    if factory in {"ZHIPU-AI", "Anthropic"} and api_base:
        # These drivers ignore a stored address and always call the public root; the gateway honours it, as for chat.
        return
    driver = CvModel[factory](key="upstream-key", model_name="served-model", base_url=api_base)

    assert (target.base_url, target.model_name) == _driver_address(driver)
    # The driver calls chat.completions on this client (Anthropic's: messages), which is the path the gateway relays to.
    assert target.endpoint_url("chat") == f"{target.base_url}/{'v1/messages' if factory == 'Anthropic' else 'chat/completions'}"


# Speech drivers of relayed providers that do not post OpenAI's form: DashScope has a protocol of its own.
_OTHER_SPEECH_PROTOCOLS = {"Tongyi-Qianwen"}
# Servers whose documentation has OpenAI's endpoint on the root their chat models use, and for which there is no driver.
_SPEECH_WITHOUT_DRIVER = {"VLLM", "OpenAI-API-Compatible", "LocalAI", "SILICONFLOW"}


# The same for the speech of a model that reads aloud: DashScope's is not OpenAI's, and these five have no driver for it.
_VOICES_WITHOUT_DRIVER = {"VLLM", "OpenAI-API-Compatible", "LocalAI", "ZHIPU-AI", "GiteeAI"}


def _speech_address(driver: Any) -> str:
    """Where a speech driver posts to: its OpenAI client's root, or the root it builds the URL from."""
    return str(driver.client.base_url if hasattr(driver, "client") else driver.base_url).rstrip("/")


@pytest.mark.parametrize("factory", sorted(RELAY_FACTORIES))
def test_speech_registrations_are_relayed_where_a_speech_driver_posts_openais_form(factory):
    from core.llm import Seq2txtModel

    assert ("speech2text" in relay_types(factory)) == ((factory in Seq2txtModel and factory not in _OTHER_SPEECH_PROTOCOLS) or factory in _SPEECH_WITHOUT_DRIVER)


@pytest.mark.parametrize("factory", sorted(factory for factory in RELAY_FACTORIES if "speech2text" in relay_types(factory)))
@pytest.mark.parametrize("api_base", ["", "http://models.internal:8000", "http://models.internal:8000/v1/", "http://models.internal:8000/proxy"])
def test_speech_address_matches_the_speech_driver(factory, api_base):
    from core.llm import Seq2txtModel

    if api_base == "" and factory in _SELF_HOSTED:
        with pytest.raises(ModelUnavailable):
            upstream_from_config(_config(factory, api_base), MODEL_ID, "speech2text")
        return
    target = upstream_from_config(_config(factory, api_base), MODEL_ID, "speech2text")
    assert target.endpoint_url("speech2text") == f"{target.base_url}/audio/transcriptions"
    if factory in _SPEECH_WITHOUT_DRIVER:
        assert target.base_url == ensure_api_version(upstream_from_config(_config(factory, api_base), MODEL_ID).base_url)
        return
    driver = Seq2txtModel[factory](key="upstream-key", model_name="served-model", base_url=api_base)

    assert (target.base_url, target.model_name) == (_speech_address(driver), driver.model_name)


@pytest.mark.parametrize("factory", sorted(RELAY_FACTORIES))
def test_voices_are_relayed_where_a_driver_calls_openais_endpoint(factory):
    from core.llm import TTSModel

    assert ("tts" in relay_types(factory)) == ((factory in TTSModel and factory not in _OTHER_SPEECH_PROTOCOLS) or factory in _VOICES_WITHOUT_DRIVER)


@pytest.mark.parametrize("factory", sorted(factory for factory in RELAY_FACTORIES if "tts" in relay_types(factory)))
@pytest.mark.parametrize("api_base", ["", "http://models.internal:8000", "http://models.internal:8000/v1/", "http://models.internal:8000/proxy"])
def test_the_address_of_a_voice_matches_the_driver(factory, api_base):
    from core.llm import TTSModel

    if api_base == "" and factory in _SELF_HOSTED:
        with pytest.raises(ModelUnavailable):
            upstream_from_config(_config(factory, api_base), MODEL_ID, "tts")
        return
    target = upstream_from_config(_config(factory, api_base), MODEL_ID, "tts")
    assert target.endpoint_url("tts") == f"{target.base_url}/audio/speech" and not target.speaks_in_session
    if factory in _VOICES_WITHOUT_DRIVER:
        chat = upstream_from_config(_config(factory, api_base), MODEL_ID).base_url
        assert target.base_url == (chat if factory == "ZHIPU-AI" else ensure_api_version(chat))
        return
    driver = TTSModel[factory]("upstream-key", "served-model", base_url=api_base)

    assert (target.base_url, target.model_name) == (driver.base_url.rstrip("/"), driver.model_name)


@pytest.mark.parametrize(
    ("factory", "model_name", "speaks"),
    [
        ("OpenAI", "gpt-realtime-2.1-mini", True),
        ("OpenAI", "gpt-realtime-2.1", True),
        ("OpenAI", "gpt-4o-mini-tts", False),
        # Its Realtime API is OpenAI's; what another service has under such a name is on its own ``audio/speech``.
        ("OpenAI-API-Compatible", "gpt-realtime-2.1-mini", False),
    ],
)
def test_only_openais_realtime_models_speak_in_a_session(factory, model_name, speaks):
    target = upstream_from_config(_config(factory, "http://models.internal:8000", model_name), MODEL_ID, "tts")

    assert target.speaks_in_session is speaks
    if speaks:
        assert target.realtime_url() == f"ws://models.internal:8000/v1/realtime?model={model_name}"


@pytest.mark.parametrize(
    ("api_base", "expected"),
    [
        ("", "wss://api.openai.com/v1/realtime?intent=transcription"),
        ("https://proxy.internal/openai", "wss://proxy.internal/openai/v1/realtime?intent=transcription"),
        ("http://127.0.0.1:9000/v1/", "ws://127.0.0.1:9000/v1/realtime?intent=transcription"),
    ],
)
def test_a_live_session_is_opened_under_the_same_root(api_base, expected):
    assert upstream_from_config(_config("OpenAI", api_base, "gpt-live-transcribe"), MODEL_ID, "speech2text").realtime_url() == expected


def test_vision_is_a_capability_of_the_chat_endpoint():
    assert endpoints_of(("image2text",)) == ("chat",)
    assert endpoints_of(("image2text", "chat", "embedding", "rerank", "speech2text")) == ("chat", "embedding", "rerank", "speech2text")
    assert endpoints_of(("tts",)) == ("tts",) and endpoints_of(("ocr",)) == ()
    with pytest.raises(ModelUnavailable) as raised:
        upstream_from_config(_config("DeepSeek", ""), MODEL_ID, "image2text")
    assert raised.value.reason == "endpoint_not_supported"


@pytest.mark.parametrize("factory", sorted(set(_HOSTED) - set(_HOSTED_WITH_EMBEDDING)))
def test_chat_only_providers_do_not_relay_embeddings(factory):
    assert "embedding" not in relay_types(factory)
    with pytest.raises(ModelUnavailable) as raised:
        upstream_from_config(_config(factory, ""), MODEL_ID, "embedding")

    assert raised.value.reason == "endpoint_not_supported"


def test_providers_outside_the_rules_relay_nothing():
    assert relay_types("Unregistered") == frozenset()


@pytest.mark.parametrize("api_base", _OPENAI_BASE_URLS)
def test_openai_image_models_are_called_on_the_images_api_of_the_same_root(api_base):
    """OpenAI's SDK posts image requests to ``images/generations`` under the base URL the chat calls use."""
    target = upstream_from_config(_config("OpenAI", api_base, "gpt-image-2.6-sunburst"), MODEL_ID, IMAGE_GENERATION)

    assert target.endpoint_url(IMAGE_GENERATION) == f"{(api_base or 'https://api.openai.com/v1').rstrip('/')}/images/generations"
    assert target.model_name == "gpt-image-2.6-sunburst"


@pytest.mark.parametrize("api_base", _OPENAI_BASE_URLS)
def test_openai_image_models_take_edits_on_the_same_root(api_base):
    """OpenAI's SDK posts ``images.edit()`` to ``images/edits`` under the base URL its other calls use."""
    target = upstream_from_config(_config("OpenAI", api_base, "gpt-image-2.6-sunburst"), MODEL_ID, IMAGE_GENERATION)

    assert target.image_edits
    assert target.endpoint_url(IMAGE_EDITS) == f"{(api_base or 'https://api.openai.com/v1').rstrip('/')}/images/edits"
    # The endpoint is the image models': a chat model of the same service is not offered on it.
    assert not upstream_from_config(_config("OpenAI", api_base, "gpt-5.4"), MODEL_ID, "chat").image_edits


def test_where_a_providers_image_models_take_the_images_to_work_from():
    # OpenAI has an endpoint for them; Ark reads them from the generation request, so its models have no second endpoint.
    assert (image_endpoints("OpenAI"), image_endpoints("VolcEngine"), image_endpoints("Gemini")) == (
        ("images.generations", "images.edits"),
        ("images.generations",),
        ("images.generations", "images.edits"),
    )
    assert not upstream_from_config(_config("VolcEngine", "", "doubao-seedream-5-5-261028"), MODEL_ID, IMAGE_GENERATION).image_edits
    assert (takes_reference_images("OpenAI"), takes_reference_images("VolcEngine")) == (True, True)
    # A provider whose image models are not relayed, and one outside the rules.
    assert (takes_reference_images("SILICONFLOW"), takes_reference_images("Gemini")) == (False, True)


_ARK = "https://ark.cn-beijing.volces.com/api/v3"


@pytest.mark.parametrize("api_base", ["", _ARK, f"{_ARK}/", "https://relay.internal/ark/api/v3", "https://relay.internal/custom"])
def test_volcengine_image_models_are_called_where_the_image_driver_calls_them(api_base):
    from core.llm import ImageGenerationModel

    driver = ImageGenerationModel["VolcEngine"]("upstream-key", "doubao-seedream-5-5-261028", base_url=api_base)
    target = upstream_from_config(_config("VolcEngine", api_base, "doubao-seedream-5-5-261028"), MODEL_ID, IMAGE_GENERATION)

    # The SDK the driver uses posts to ``images/generations`` under its base URL, with or without reference images.
    assert target.endpoint_url(IMAGE_GENERATION) == f"{str(driver.async_client.base_url).rstrip('/')}/images/generations"
    assert (target.model_name, target.authorization()) == (driver.model_name, f"Bearer {driver.async_client.api_key}")


@pytest.mark.parametrize(
    "stored",
    [
        "upstream-key",
        '{"ark_api_key": "upstream-key"}',
        '{"api_key": "upstream-key"}',
        # The endpoint a connection names is its chat model's: an image model is called by its own name.
        '{"api_key": "upstream-key", "endpoint_id": "ep-chat"}',
        '{"ark_api_key": "upstream-key", "ep_id": "ep-chat"}',
    ],
)
def test_volcengine_key_is_read_out_of_the_stored_credential(stored):
    target = upstream_from_config(_config("VolcEngine", "", "doubao-seedream-5-5-261028", stored), MODEL_ID, IMAGE_GENERATION)

    assert target.authorization() == "Bearer upstream-key"
    assert target.model_name == "doubao-seedream-5-5-261028"


@pytest.mark.parametrize("stored", ["", '{"ark_api_key": ""}', "[]", '{"ark_api_key": "upstream-key", "ep_id": "ep-a", "endpoint_id": "ep-b"}', '{"ark_api_key": "upstream-key"'])
def test_a_volcengine_credential_that_cannot_be_read_makes_the_model_unavailable(stored):
    with pytest.raises(ModelUnavailable) as refused:
        upstream_from_config(_config("VolcEngine", "", "doubao-seedream-5-5-261028", stored), MODEL_ID, IMAGE_GENERATION)

    assert refused.value.reason == "invalid_credential"
    # What was stored is not repeated: it may hold the key.
    assert refused.value.__cause__ is None and "upstream-key" not in str(refused.value)


@pytest.mark.parametrize("model_type", ["chat", "image2text", "embedding", "rerank"])
def test_volcengine_relays_only_image_and_video_models(model_type):
    # Its chat models are reached by an endpoint the stored credential may name, which the gateway does not resolve.
    assert relay_types("VolcEngine") == frozenset({IMAGE_GENERATION, VIDEO_GENERATION})
    with pytest.raises(ModelUnavailable) as refused:
        upstream_from_config(_config("VolcEngine", "", "doubao-seed-2-0-pro"), MODEL_ID, model_type)
    assert refused.value.reason == "endpoint_not_supported"


def test_image_generation_is_relayed_only_for_providers_whose_rule_says_so():
    assert IMAGE_GENERATION in relay_types("OpenAI")
    assert endpoints_of(["image_generation"]) == (IMAGE_GENERATION,)
    # A provider is added with its own address rule; until then its image models are listed as not servable.
    assert sorted(factory for factory in RELAY_FACTORIES if IMAGE_GENERATION in relay_types(factory)) == ["BFL", "Gemini", "Kling", "OpenAI", "Tongyi-Qianwen", "VolcEngine"]
    with pytest.raises(ModelUnavailable) as refused:
        upstream_from_config(_config("SILICONFLOW", ""), MODEL_ID, IMAGE_GENERATION)
    assert refused.value.reason == "endpoint_not_supported"


@pytest.mark.parametrize("provider, name", image_providers.MODELS.items())
def test_media_image_targets_share_the_platform_adapter(provider: str, name: str) -> None:
    target = upstream_from_config(_config(provider, "", name + "___instance"), MODEL_ID, IMAGE_GENERATION)
    assert target.image_edits and target.endpoint == image_providers.endpoint(provider, "")
    assert not target.responses and not target.messages_root
    with pytest.raises(ModelUnavailable, match="model_not_available"):
        upstream_from_config(_config(provider, "", "other"), MODEL_ID, IMAGE_GENERATION)


@pytest.mark.parametrize("provider, name", [(provider, name) for provider, names in VIDEO_MODELS.items() for name in names])
def test_video_targets_pass_only_the_pinned_model_and_credential_to_video_adapter(provider: str, name: str) -> None:
    config = {**_config(provider, "", name), "api_key_payload": "full-credential"}
    target = upstream_from_config(config, MODEL_ID, VIDEO_GENERATION)
    assert (target.model_name, target.api_key) == (name, "full-credential")
    assert "full-credential" not in repr(target)
    with pytest.raises(ModelUnavailable, match="model_not_available"):
        upstream_from_config(_config(provider, "", "other"), MODEL_ID, VIDEO_GENERATION)


@pytest.mark.parametrize("provider", sorted(_MEDIA_ONLY))
def test_media_providers_never_relay_text(provider: str) -> None:
    with pytest.raises(ModelUnavailable, match="endpoint_not_supported"):
        upstream_from_config(_config(provider, ""), MODEL_ID, "chat")
