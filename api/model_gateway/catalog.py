"""The only gateway module that reads model configuration.

It asks ``model_provider_service`` for a registered model's connection and
turns it into the upstream address a relay needs. The address rules mirror
what the ``core/llm`` drivers of the same providers do today: the same root
URL (with ``/v1`` added by ``ensure_api_version`` where the driver adds it) and
the ``___`` suffix removed from the model name.
``tests/unit/test_model_gateway_catalog.py`` pins that equivalence, so a
driver change that moves the address shows up there.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

from sqlalchemy.ext.asyncio import AsyncSession

from api.db.services import model_provider_service
from common import image_providers
from common.realtime_speech import speaks_in_session
from common.url_utils import append_path_segment, ensure_api_version, strip_trailing_segment
from common.video_protocol import VIDEO_MODELS
from common.volc_auth import decode_volc_credentials

_DASHSCOPE_COMPATIBLE_ROOT = "https://dashscope.aliyuncs.com/compatible-mode/v1"


def _dashscope_compatible_root(configured: str) -> str:
    """DashScope's OpenAI-compatible root for a Tongyi-Qianwen registration.

    The chat driver sends a compatible root to the OpenAI protocol as is, and
    uses the same default when the registration is empty. The embedding driver
    uses the native ``/api/v1`` API of the same host instead, so a native root
    on an Alibaba Cloud host is moved to that host's compatible root. A native
    root elsewhere (a private proxy) has no known compatible root.
    """
    base_url = configured.rstrip("/") or _DASHSCOPE_COMPATIBLE_ROOT
    parsed = urlsplit(base_url)
    host = parsed.hostname or ""
    if host.endswith(".aliyuncs.com") and (parsed.path == "" or parsed.path.endswith("/api/v1")):
        return urlunsplit(parsed._replace(path=parsed.path.removesuffix("/api/v1") + "/compatible-mode/v1"))
    if parsed.path.endswith("/api/v1"):
        raise ModelUnavailable("unsupported_base_url")
    return base_url


_DASHSCOPE_NATIVE_ROOT = "https://dashscope.aliyuncs.com/api/v1"
_DASHSCOPE_HOSTS = frozenset({"dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com"})
# What an upstream speaks on an endpoint when it is not what the gateway takes there:
# DashScope's native rerank service, and Anthropic's Messages API for chat models.
DASHSCOPE = "dashscope"
ANTHROPIC = "anthropic"
ANTHROPIC_VERSION = "2023-06-01"
# The capability of a model that makes images, and the endpoint it is called on: OpenAI's Images API.
IMAGE_GENERATION = "image_generation"
VIDEO_GENERATION = "video_generation"
# OpenAI's endpoint for the images an image model works from, which it takes as files of a multipart form.
IMAGE_EDITS = "image_edits"
# The capability of a model that turns speech into text. It is called with a recording, on OpenAI's
# ``audio/transcriptions``, or with audio as it is spoken, in a transcription session of OpenAI's Realtime API.
SPEECH_TO_TEXT = "speech2text"
# What the two are called on the data plane, in the catalog and in the request logs.
TRANSCRIPTIONS = "audio.transcriptions"
REALTIME = "realtime"
# The capability of a model that reads a text aloud, and what OpenAI's ``audio/speech`` is called.
TEXT_TO_SPEECH = "tts"
SPEECH = "audio.speech"
_ANTHROPIC_ROOT = "https://api.anthropic.com"


def _dashscope_messages_root(compatible_root: str) -> str:
    """DashScope's Anthropic-protocol root on the host of a compatible root.

    Only Alibaba Cloud's own hosts are known to carry it; a private proxy in
    front of the compatible API has no Messages surface the gateway knows of.
    """
    parsed = urlsplit(compatible_root)
    if (parsed.hostname or "") not in _DASHSCOPE_HOSTS:
        return ""
    return urlunsplit(parsed._replace(path="/apps/anthropic", query="", fragment=""))


def _dashscope_serves_responses(model_name: str) -> bool:
    """Whether DashScope's Responses API serves a model in full.

    The API is there for the whole service and answers for few of its models. Replayed with Codex's own
    requests on 2026-12-03: the qwen3.5 family passed all three kinds (with the web search tool, without it,
    and a follow-up that carries a tool result). ``qwen-plus`` and ``qwen-flash`` answered the first request
    and refused the follow-up in DashScope's own agent layer; ``qwen-max`` and the models DashScope resells
    were not served at all. Chat completions DashScope has for every model, so every other model is asked
    there (see ``responses_bridge``), a model newer than this list included until it has been measured.
    """
    return model_name.lower().startswith("qwen3.5-")


def _anthropic_root(configured: str) -> str:
    """The root the Anthropic driver hands to its client, which adds ``/v1/messages`` itself.

    Registrations often carry the ``/v1`` of the OpenAI habit; the driver takes
    it off, and so does this. Anthropic-compatible endpoints of other vendors
    are registered under the same provider with their own root.
    """
    return strip_trailing_segment((configured or _ANTHROPIC_ROOT).rstrip("/"), "v1")


def _dashscope_rerank_url(configured: str) -> str:
    """DashScope's native text-rerank service, on the host the rerank driver calls.

    Only ``qwen3-rerank`` has an OpenAI-shaped endpoint; the native service
    serves every rerank model, and it is what the driver uses. The mapping of
    the stored base URL repeats ``core.llm.dashscope_transport.native_http_api_url``.
    """
    base_url = configured.rstrip("/")
    parsed = urlsplit(base_url or _DASHSCOPE_NATIVE_ROOT)
    path = parsed.path.rstrip("/")
    if not path.endswith("/api/v1"):
        if parsed.hostname not in _DASHSCOPE_HOSTS or path not in {"", "/compatible-mode/v1"}:
            raise ModelUnavailable("unsupported_base_url")
        path = "/api/v1"
    return urlunsplit(parsed._replace(path=path + "/services/rerank/text-rerank/text-rerank"))


def _rerank_appended(configured: str) -> str:
    return append_path_segment(configured, "rerank")


def _rerank_versioned(configured: str) -> str:
    return append_path_segment(ensure_api_version(strip_trailing_segment(configured, "rerank")), "rerank")


def _novita_rerank(configured: str) -> str:
    # Novita accepts both a shared API root and a model-specific private URL.
    if urlsplit(configured).path.rstrip("/").endswith(("/openai", "/v1")):
        return _rerank_appended(configured)
    return configured


def _rerank_as_stored(configured: str) -> str:
    # Jina-style drivers post to the stored address itself.
    return configured


def _rerank_cohere_client(configured: str) -> str:
    # Cohere's client treats the address it is given as the versioned root and always adds the path.
    return f"{configured.rstrip('/')}/rerank" if configured else ""


@dataclass(frozen=True, slots=True)
class _RerankRule:
    """How a provider's stored address becomes the URL its rerank driver posts to.

    Rerank registrations do not share the chat root: each driver derives its
    own URL, so each rule repeats one driver.
    """

    url: Callable[[str], str]
    # Used when the registration leaves the base URL empty.
    default_base_url: str = ""
    # Empty when the upstream takes the Cohere/Jina request as it is.
    dialect: str = ""


@dataclass(frozen=True, slots=True)
class _AddressRule:
    """How one provider's stored base URL becomes the versioned upstream root."""

    # Used when the registration leaves the base URL empty.
    default_base_url: str = ""
    # Capabilities whose driver takes the address as it is stored. The others' drivers add ``/v1`` to an address
    # without a version segment, and one provider's drivers do not all do the same.
    verbatim: frozenset[str] = frozenset()
    # A provider-specific mapping of the stored base URL; replaces ``default_base_url``.
    root: Callable[[str], str] | None = None
    # Capabilities whose driver uses this root. A provider whose embedding driver
    # is registered with another address shape is relayed for chat only, and one
    # without a vision driver has no ``image2text`` registrations to relay.
    model_types: frozenset[str] = frozenset({"chat", "image2text", "embedding"})
    # Set when the provider's rerank driver posts the Cohere/Jina shape, or a dialect the gateway translates.
    rerank: _RerankRule | None = None
    # What the provider speaks for chat; empty for the OpenAI protocol.
    dialect: str = ""
    # The provider's service offers OpenAI's Responses API next to chat completions: for all of its models, or
    # for those this says. A service is not one thing here, so the answer is by model wherever one was measured
    # to differ. Self-hosted servers differ too; theirs is tried, and one without the API is asked over chat
    # completions from then on. A model without the API is served on ``/v1/responses`` all the same, through
    # ``responses_bridge``.
    responses: bool | Callable[[str], bool] = False
    # The provider's service also takes Anthropic Messages requests for its chat models: this maps the
    # resolved root to the one that carries ``/v1/messages``. A caller that speaks Messages is then served
    # there, without translation. Set only for providers checked against their live service.
    messages: Callable[[str], str] | None = None
    # The key the service takes, read out of the stored credential where a provider stores more than the key.
    credential: Callable[[str], str] | None = None
    # Where the provider's image models take the images to work from: ``IMAGE_EDITS`` for OpenAI's own endpoint
    # for them, ``IMAGE_GENERATION`` for a service that reads them from the JSON of the generation request itself.
    # Empty when the gateway carries none to them.
    reference_images: str = ""
    # The service has OpenAI's realtime transcription sessions, at ``realtime`` under the same root. Set only for
    # providers checked against their live service: others use the path for protocols of their own.
    live_transcription: bool = False
    # The service has models that speak in a session of OpenAI's Realtime API and not on ``audio/speech``. The gateway
    # reads the text to them there (see ``speech``). Set only for providers checked against their live service.
    live_speech: bool = False

    @property
    def capabilities(self) -> frozenset[str]:
        return self.model_types | {"rerank"} if self.rerank is not None else self.model_types

    def serves_responses(self, model_name: str) -> bool:
        """Whether the service has the Responses API for this model."""
        return self.responses(model_name) if callable(self.responses) else self.responses


def _hosted(
    default_base_url: str,
    *,
    embedding: bool = False,
    vision: bool = False,
    transcription: bool = False,
    speech: bool = False,
    rerank: _RerankRule | None = None,
    verbatim: Iterable[str] = ("chat",),
) -> _AddressRule:
    """A hosted OpenAI-protocol provider: its drivers fall back to the provider's public root.

    Most chat drivers hand the stored base URL to LiteLLM as it is; the other
    drivers, and the chat drivers built on OpenAI's own client, add ``/v1``.
    """
    offered = {"chat": True, "embedding": embedding, "image2text": vision, SPEECH_TO_TEXT: transcription, TEXT_TO_SPEECH: speech}
    return _AddressRule(default_base_url=default_base_url, model_types=frozenset(kind for kind, there in offered.items() if there), rerank=rerank, verbatim=frozenset(verbatim))


# What a self-hosted server of the OpenAI protocol is relayed for. LM Studio serves no speech models.
_SELF_HOSTED = frozenset({"chat", "image2text", "embedding", SPEECH_TO_TEXT, TEXT_TO_SPEECH})

# Providers the gateway relays to: over the OpenAI ``/v1/...`` protocol unless
# the rule names another dialect. Others are added one by one together with
# their address rule and a contract test.
_RELAY_RULES: dict[str, _AddressRule] = {
    "VLLM": _AddressRule(model_types=_SELF_HOSTED, responses=True, rerank=_RerankRule(_rerank_cohere_client)),
    "OpenAI-API-Compatible": _AddressRule(model_types=_SELF_HOSTED, responses=True, rerank=_RerankRule(_rerank_appended)),
    "Xinference": _AddressRule(model_types=_SELF_HOSTED, responses=True, rerank=_RerankRule(_rerank_versioned)),
    "LocalAI": _AddressRule(model_types=_SELF_HOSTED, responses=True, rerank=_RerankRule(_rerank_appended)),
    "LM-Studio": _AddressRule(responses=True),
    # The image models are called on ``images/generations`` and ``images/edits``, as OpenAI's SDK and the image
    # driver do; that driver alone takes the stored address as it is.
    "OpenAI": _AddressRule(
        default_base_url="https://api.openai.com/v1",
        verbatim=frozenset({IMAGE_GENERATION}),
        responses=True,
        model_types=frozenset({"chat", "image2text", "embedding", IMAGE_GENERATION, SPEECH_TO_TEXT, TEXT_TO_SPEECH}),
        reference_images=IMAGE_EDITS,
        live_transcription=True,
        live_speech=True,
    ),
    "Gemini": _AddressRule(model_types=frozenset({IMAGE_GENERATION}), reference_images=IMAGE_EDITS),
    "Kling": _AddressRule(model_types=frozenset({IMAGE_GENERATION, VIDEO_GENERATION}), reference_images=IMAGE_EDITS),
    "BFL": _AddressRule(model_types=frozenset({IMAGE_GENERATION}), reference_images=IMAGE_EDITS),
    "Google Cloud": _AddressRule(model_types=frozenset({VIDEO_GENERATION})),
    # Ark's image models use ``images/generations`` under the root its drivers use (checked against the live
    # service with Seedream 5.5). Ark has no edits endpoint: the images to work from go in that request's own
    # ``image`` field. Its chat models are reached by an endpoint the stored credential may name instead of the
    # model, which the gateway does not resolve.
    "VolcEngine": _AddressRule(
        default_base_url="https://ark.cn-beijing.volces.com/api/v3",
        verbatim=frozenset({IMAGE_GENERATION}),
        model_types=frozenset({IMAGE_GENERATION, VIDEO_GENERATION}),
        credential=lambda stored: decode_volc_credentials(stored)[0],
        reference_images=IMAGE_GENERATION,
    ),
    # DashScope serves the Responses API on its compatible root, for some of its models, and the Messages API
    # under ``/apps/anthropic`` of the same host (both checked against the live service).
    "Tongyi-Qianwen": _AddressRule(
        model_types=frozenset({"chat", "image2text", "embedding", IMAGE_GENERATION}),
        reference_images=IMAGE_EDITS,
        root=_dashscope_compatible_root,
        # Embeddings are the native API's in the driver; here they follow the chat root.
        verbatim=frozenset({"chat", "embedding", IMAGE_GENERATION}),
        responses=_dashscope_serves_responses,
        messages=_dashscope_messages_root,
        rerank=_RerankRule(_dashscope_rerank_url, dialect=DASHSCOPE),
    ),
    # The Messages API, relayed as it is and only on ``/v1/messages``. The vision
    # driver sends image blocks to the same API.
    "Anthropic": _AddressRule(root=_anthropic_root, verbatim=frozenset({"chat", "image2text"}), model_types=frozenset({"chat", "image2text"}), dialect=ANTHROPIC),
    # Hosted providers the chat drivers reach over the OpenAI protocol. The
    # defaults repeat ``core.llm.FACTORY_DEFAULT_BASE_URL`` and the constructor
    # defaults of the drivers; the contract test compares them one by one.
    # Embeddings are relayed where the embedding driver is ``OpenAIEmbed`` on
    # the same root, vision registrations where the vision driver calls chat
    # completions on it. Rerank is relayed where the rerank driver posts the
    # Cohere/Jina request, to the URL that driver derives. Transcription and
    # speech are relayed where the driver calls OpenAI's endpoint for them.
    # Without a driver, SiliconFlow's transcriptions and the speech of Zhipu
    # and Gitee AI are documented on the root their chat models use.
    "DeepSeek": _hosted("https://api.deepseek.com/v1"),
    "Moonshot": _hosted("https://api.moonshot.cn/v1", vision=True),
    # The vision driver always calls the public root; a stored address is honoured here, as it is for chat.
    "ZHIPU-AI": _hosted("https://open.bigmodel.cn/api/paas/v4", vision=True, transcription=True, speech=True, verbatim=("chat", "image2text", SPEECH_TO_TEXT, TEXT_TO_SPEECH)),
    "SILICONFLOW": _hosted("https://api.siliconflow.cn/v1", vision=True, transcription=True, speech=True, rerank=_RerankRule(_rerank_appended, "https://api.siliconflow.cn/v1/rerank")),
    "StepFun": _hosted("https://api.stepfun.com/v1", vision=True, transcription=True, speech=True),
    "01.AI": _hosted("https://api.lingyiwanwu.com/v1", vision=True),
    "BaiduYiyan": _hosted("https://qianfan.baidubce.com/v2", vision=True),
    "Tencent Hunyuan": _hosted("https://api.hunyuan.cloud.tencent.com/v1", vision=True),
    "PPIO": _hosted("https://api.ppinfra.com/v3/openai", rerank=_RerankRule(_rerank_appended, "https://api.ppinfra.com/v3/openai")),
    "NovitaAI": _hosted("https://api.novita.ai/v3/openai", rerank=_RerankRule(_novita_rerank, "https://api.novita.ai/v3/openai/rerank")),
    "GiteeAI": _hosted("https://ai.gitee.com/v1", transcription=True, speech=True, rerank=_RerankRule(_rerank_as_stored, "https://ai.gitee.com/v1/rerank")),
    "302.AI": _hosted("https://api.302.ai/v1", rerank=_RerankRule(_rerank_as_stored, "https://api.302.ai/v1/rerank")),
    "Jiekou.AI": _hosted("https://api.jiekou.ai/openai", rerank=_RerankRule(_rerank_as_stored, "https://api.jiekou.ai/openai/v1/rerank")),
    "LongCat": _hosted("https://api.longcat.chat/openai"),
    "n1n": _hosted("https://api.n1n.ai/v1", verbatim=()),
    "Avian": _hosted("https://api.avian.io/v1", verbatim=()),
    "CometAPI": _hosted("https://api.cometapi.com/v1", embedding=True, transcription=True, speech=True),
    "DeerAPI": _hosted("https://api.deerapi.com/v1", embedding=True, transcription=True, speech=True),
    "PerfXCloud": _hosted("https://cloud.perfxlab.cn/v1", embedding=True),
    "Upstage": _hosted("https://api.upstage.ai/v1/solar", embedding=True),
    "Astraflow": _hosted("https://api-us-ca.umodelverse.ai/v1", embedding=True, verbatim=()),
    "Astraflow-CN": _hosted("https://api.modelverse.cn/v1", embedding=True, verbatim=()),
    "FuturMix": _hosted("https://futurmix.ai/v1", embedding=True, vision=True, transcription=True, speech=True, rerank=_RerankRule(_rerank_appended, "https://futurmix.ai/v1"), verbatim=()),
}
RELAY_FACTORIES: frozenset[str] = frozenset(_RELAY_RULES)
# Paths under the provider's root. Rerank has none: its rule yields the whole URL.
_ENDPOINT_PATHS: dict[str, str] = {
    "chat": "chat/completions",
    "embedding": "embeddings",
    "responses": "responses",
    IMAGE_GENERATION: "images/generations",
    IMAGE_EDITS: "images/edits",
    SPEECH_TO_TEXT: "audio/transcriptions",
    TEXT_TO_SPEECH: "audio/speech",
}
# The endpoint each registered capability is called on. ``image2text`` is a
# model that reads images: the vision drivers send it chat completions with
# image parts, so to the gateway it is a chat model registered under another name.
_ENDPOINT_OF: dict[str, str] = {
    "chat": "chat",
    "image2text": "chat",
    "embedding": "embedding",
    "rerank": "rerank",
    IMAGE_GENERATION: IMAGE_GENERATION,
    VIDEO_GENERATION: VIDEO_GENERATION,
    SPEECH_TO_TEXT: SPEECH_TO_TEXT,
    TEXT_TO_SPEECH: TEXT_TO_SPEECH,
}
SUPPORTED_MODEL_TYPES: frozenset[str] = frozenset(_ENDPOINT_OF)
VISION = "image2text"


def relay_types(factory: str) -> frozenset[str]:
    """The capabilities the gateway can relay for a provider; empty when it is not in the rules."""
    rule = _RELAY_RULES.get(factory)
    return rule.capabilities & SUPPORTED_MODEL_TYPES if rule is not None else frozenset()


def dialect_of(factory: str) -> str:
    """What a provider speaks for chat: ``anthropic``, or empty for the OpenAI protocol."""
    rule = _RELAY_RULES.get(factory)
    return rule.dialect if rule is not None else ""


def chat_endpoints(factory: str) -> tuple[str, ...]:
    """The data plane endpoints a provider's chat models can be called on."""
    rule = _RELAY_RULES.get(factory)
    if rule is None or "chat" not in rule.capabilities:
        return ()
    if rule.dialect == ANTHROPIC:
        return ("messages",)
    # On ``responses`` a model is relayed where its service has the API and asked over chat completions where not.
    return ("chat.completions", "messages", "responses")


def image_endpoints(factory: str) -> tuple[str, ...]:
    """The data plane endpoints a provider's image models can be called on."""
    rule = _RELAY_RULES.get(factory)
    if rule is None or IMAGE_GENERATION not in rule.capabilities:
        return ()
    return ("images.generations", "images.edits") if rule.reference_images == IMAGE_EDITS else ("images.generations",)


def takes_reference_images(factory: str) -> bool:
    """Whether the gateway carries images to a provider's image models, on either of the two endpoints."""
    rule = _RELAY_RULES.get(factory)
    return rule is not None and bool(rule.reference_images)


def transcribes_live(factory: str) -> bool:
    """Whether a provider's service has OpenAI's realtime transcription sessions."""
    rule = _RELAY_RULES.get(factory)
    return rule is not None and rule.live_transcription


def endpoints_of(model_types: Iterable[str]) -> tuple[str, ...]:
    """The endpoints that serve these capabilities, each once, in the order given."""
    return tuple(dict.fromkeys(_ENDPOINT_OF[kind] for kind in model_types if kind in _ENDPOINT_OF))


def endpoint_path(name: str) -> str:
    """Where a caller finds a data plane endpoint: ``chat.completions`` is ``/v1/chat/completions``."""
    return f"/v1/{name.replace('.', '/')}"


# Drivers treat these stored values as "no credential".
_NO_CREDENTIAL = frozenset({"", "x"})


class ModelUnavailable(Exception):
    """The registered model cannot be served through the gateway right now."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class UpstreamTarget:
    """Where and how to reach one registered model."""

    model_id: str
    factory: str
    model_name: str
    base_url: str
    api_key: str = field(repr=False)
    # The whole URL of the one endpoint this target is for, when it is not a path under ``base_url``.
    endpoint: str | None = None
    # The protocol the upstream speaks on that endpoint when the gateway has to translate; empty otherwise.
    dialect: str = ""
    # The service also takes OpenAI Responses requests for this model, at ``responses`` under the same root.
    responses: bool = False
    # The service also takes Anthropic Messages requests, at ``/v1/messages`` under this root; empty when it does not.
    messages_root: str = ""
    # The service has OpenAI's ``images/edits`` for this image model, under the same root.
    image_edits: bool = False
    # The model speaks in a session of the service's Realtime API, not on ``audio/speech``.
    speaks_in_session: bool = False

    def messages_surface(self) -> "UpstreamTarget | None":
        """This model on its service's own Messages API, or ``None`` when the service has none.

        A caller that speaks Messages is served there as it is: thinking,
        cache marks, images in tool results and server tools are then the
        service's to honour, not the gateway's to translate.
        """
        if self.dialect or self.endpoint or not self.messages_root:
            return None
        return replace(self, base_url=self.messages_root, dialect=ANTHROPIC, messages_root="", responses=False)

    def endpoint_url(self, model_type: str) -> str:
        if self.endpoint:
            return self.endpoint
        if self.dialect == ANTHROPIC:
            # Whatever the caller's endpoint, this service has only the Messages API.
            return f"{self.base_url}/v1/messages"
        return f"{self.base_url}/{_ENDPOINT_PATHS[model_type]}"

    def realtime_url(self) -> str:
        """Where a session of this model is opened.

        A model that speaks is named in the address. One that transcribes is not: OpenAI refuses it there, and takes it
        from ``session.update``.
        """
        root = urlsplit(self.base_url)
        query = f"model={quote(self.model_name, safe='')}" if self.speaks_in_session else "intent=transcription"
        return urlunsplit(("ws" if root.scheme == "http" else "wss", root.netloc, f"{root.path}/realtime", query, ""))

    def authorization(self) -> str | None:
        return None if self.api_key in _NO_CREDENTIAL else f"Bearer {self.api_key}"

    def credential_headers(self) -> dict[str, str]:
        """The headers that authenticate a call to this upstream."""
        if self.api_key in _NO_CREDENTIAL:
            return {}
        if self.dialect == ANTHROPIC:
            return {"x-api-key": self.api_key}
        return {"authorization": f"Bearer {self.api_key}"}


def upstream_from_config(config: Mapping[str, Any], model_id: str, model_type: str | None = None) -> UpstreamTarget:
    """Apply the relay address rules to a resolved model configuration."""
    factory = str(config.get("llm_factory") or "")
    rule = _RELAY_RULES.get(factory)
    if rule is None:
        raise ModelUnavailable("provider_not_supported")
    if model_type is not None and model_type not in rule.capabilities:
        raise ModelUnavailable("endpoint_not_supported")
    configured = str(config.get("api_base") or "").strip()
    model_name = str(config.get("llm_name") or "").split("___")[0]
    if not model_name:
        raise ModelUnavailable("missing_model_name")
    api_key = str(config.get("api_key") or "")
    if model_type == VIDEO_GENERATION:
        if model_name not in VIDEO_MODELS.get(factory, ()):
            raise ModelUnavailable("model_not_available")
        # Only the video adapter decodes this credential. It can include a service account or an Ark endpoint.
        key = str(config.get("api_key_payload") or api_key)
        return UpstreamTarget(model_id=model_id, factory=factory, model_name=model_name, base_url=configured, api_key=key)
    if model_type == IMAGE_GENERATION and factory in image_providers.MODELS:
        if model_name != image_providers.MODELS[factory]:
            raise ModelUnavailable("model_not_available")
        try:
            image_url = image_providers.endpoint(factory, configured)
        except image_providers.ImageRequestError:
            raise ModelUnavailable("unsupported_base_url") from None
        return UpstreamTarget(
            model_id=model_id, factory=factory, model_name=model_name, base_url=configured or image_providers.DEFAULT_BASES[factory], api_key=api_key, endpoint=image_url, image_edits=True
        )
    if rule.credential is not None:
        try:
            api_key = rule.credential(api_key)
        except ValueError:
            raise ModelUnavailable("invalid_credential") from None
    if model_type == "rerank" and rule.rerank is not None:
        endpoint = rule.rerank.url(configured or rule.rerank.default_base_url)
        if not endpoint:
            raise ModelUnavailable("missing_base_url")
        return UpstreamTarget(model_id=model_id, factory=factory, model_name=model_name, base_url=endpoint, api_key=api_key, endpoint=endpoint, dialect=rule.rerank.dialect)
    base_url = rule.root(configured) if rule.root is not None else (configured or rule.default_base_url).rstrip("/")
    if (model_type or "chat") not in rule.verbatim:
        base_url = ensure_api_version(base_url)
    if not base_url:
        raise ModelUnavailable("missing_base_url")
    messages_root = rule.messages(base_url) if rule.messages is not None and model_type in (None, "chat", VISION) else ""
    return UpstreamTarget(
        model_id=model_id,
        factory=factory,
        model_name=model_name,
        base_url=base_url,
        api_key=api_key,
        dialect=rule.dialect,
        responses=rule.serves_responses(model_name),
        messages_root=messages_root,
        image_edits=rule.reference_images == IMAGE_EDITS and model_type in (None, IMAGE_GENERATION),
        speaks_in_session=rule.live_speech and model_type == TEXT_TO_SPEECH and speaks_in_session(model_name),
    )


async def resolve_upstream(db: AsyncSession, tenant_id: str, model_id: str, endpoint: str) -> UpstreamTarget:
    """Resolve an owner's registered model for one endpoint, or raise ModelUnavailable.

    The model is read under whichever of its capabilities the endpoint serves,
    the endpoint's own first, so only a vision-only registration is read twice.
    """
    unavailable = ModelUnavailable("endpoint_not_supported")
    for capability in sorted((kind for kind, served_by in _ENDPOINT_OF.items() if served_by == endpoint), key=lambda kind: kind != endpoint):
        try:
            config = await model_provider_service.resolve_config(db, tenant_id, model_id, capability)
        except LookupError:
            unavailable = ModelUnavailable("model_not_available")
            continue
        try:
            return upstream_from_config(config, model_id, capability)
        except ModelUnavailable as error:
            unavailable = error
    raise unavailable


@dataclass(frozen=True, slots=True)
class RegisteredModel:
    """One registered model as the gateway catalog shows it."""

    model_id: str
    registration_order: int
    model_name: str
    provider: str
    instance_id: str
    instance_name: str
    model_types: tuple[str, ...]
    # The model, its connection and its provider are all enabled.
    available: bool
    # The provider is in the relay rules.
    relayable: bool
    # Registration time in milliseconds, for ``/v1/models``.
    created: int
    # The capabilities the provider's relay rule covers.
    relay_types: frozenset[str] = SUPPORTED_MODEL_TYPES


@dataclass(frozen=True, slots=True)
class Connection:
    """One provider instance (connection) of the owner, with or without models."""

    instance_id: str
    instance_name: str
    provider: str


def _model_relay_types(factory: str, name: str) -> frozenset[str]:
    kinds = relay_types(factory)
    if factory in image_providers.MODELS and name != image_providers.MODELS[factory]:
        kinds = kinds - {IMAGE_GENERATION}
    if name not in VIDEO_MODELS.get(factory, ()):
        kinds = kinds - {VIDEO_GENERATION}
    return kinds


async def registered_models(db: AsyncSession, tenant_id: str) -> list[RegisteredModel]:
    """Every model the owner registered, in model management's order."""
    models = []
    for model, instance, provider in await model_provider_service.models_for_owner(db, tenant_id):
        projection = model_provider_service.model_projection(model, instance, provider)
        models.append(
            RegisteredModel(
                model_id=model.id,
                registration_order=model.registration_order,
                # The upstream name: the registration suffix is not part of it.
                model_name=model.model_name.split("___")[0],
                provider=provider.provider_name,
                instance_id=instance.id,
                instance_name=instance.instance_name,
                model_types=tuple(model.model_types),
                available=projection["effective_status"] == "active",
                relayable=provider.provider_name in RELAY_FACTORIES,
                created=int(model.create_time or 0),
                relay_types=_model_relay_types(provider.provider_name, model.model_name.split("___")[0]),
            )
        )
    return models


async def connections(db: AsyncSession, tenant_id: str) -> list[Connection]:
    """Every connection of the owner, including those without models."""
    return [
        Connection(instance_id=instance.id, instance_name=instance.instance_name, provider=provider.provider_name)
        for instance, provider in await model_provider_service.instances_for_owner(db, tenant_id)
    ]
