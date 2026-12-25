"""Naming and exposure rules of the model gateway catalog, without a database."""

from dataclasses import replace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.db.db_models import GatewayModelSetting
from api.model_gateway.app import create_app
from api.model_gateway.catalog import RELAY_FACTORIES, RegisteredModel, endpoint_path, relay_types
from api.model_gateway.directory import (
    CALLABLE,
    CLOSED,
    UNAVAILABLE,
    NameSource,
    assign_names,
    build_directory,
    model_endpoints,
    supports_vision,
    transcription_endpoints,
)
from api.model_gateway.limits import Limits
from api.model_gateway.pricing import PriceTable
from api.model_gateway.store import Caller, SqlGatewayStore
from common.app_config import ModelGatewayConfig
from tests.support.model_gateway import QUIET


def _id(order: int) -> str:
    return f"{100 - order:032x}"


def _source(model_id: int, provider: str, instance: str, name: str, **extra: object) -> NameSource:
    return NameSource(model_id=_id(model_id), registration_order=model_id, provider=provider, instance_name=instance, model_name=name, **extra)  # type: ignore[arg-type]


def _registered(
    model_id: int, name: str = "qwen-plus", *, provider: str = "Tongyi-Qianwen", instance: str = "default", types: tuple[str, ...] = ("chat",), available: bool = True, relayable: bool = True
) -> RegisteredModel:
    return RegisteredModel(
        model_id=_id(model_id),
        registration_order=model_id,
        model_name=name,
        provider=provider,
        instance_id=f"{provider}-{instance}",
        instance_name=instance,
        model_types=types,
        available=available,
        relayable=relayable,
        created=1700000000000,
    )


def _setting(model_id: int, **values: object) -> GatewayModelSetting:
    return GatewayModelSetting(id=f"s{model_id}", tenant_id="t", model_id=_id(model_id), created_by="u", **{"enabled": True, "preferred": False, **values})


def test_a_unique_model_is_called_by_its_own_name():
    names = assign_names([_source(1, "Tongyi-Qianwen", "default", "qwen-plus")])

    assert names[_id(1)] == ("qwen-plus", "Tongyi-Qianwen/qwen-plus", "Tongyi-Qianwen/default/qwen-plus")


def test_the_earliest_registered_model_keeps_a_shared_name():
    names = assign_names(
        [
            _source(3, "Tongyi-Qianwen", "intl", "qwen-plus"),
            _source(2, "OpenAI-API-Compatible", "intranet", "qwen-plus"),
            _source(1, "Tongyi-Qianwen", "default", "qwen-plus"),
        ]
    )

    assert names[_id(1)] == ("qwen-plus", "Tongyi-Qianwen/qwen-plus", "Tongyi-Qianwen/default/qwen-plus")
    assert names[_id(2)] == ("OpenAI-API-Compatible/qwen-plus", "OpenAI-API-Compatible/intranet/qwen-plus")
    # Same provider and name: only the connection-qualified name is left.
    assert names[_id(3)] == ("Tongyi-Qianwen/intl/qwen-plus",)


def test_a_later_model_never_takes_a_name_from_an_existing_one():
    before = assign_names([_source(1, "VLLM", "gpu-a", "Qwen3-32B")])
    after = assign_names([_source(1, "VLLM", "gpu-a", "Qwen3-32B"), _source(9, "VLLM", "gpu-b", "Qwen3-32B")])

    assert after[_id(1)] == before[_id(1)]
    assert after[_id(9)] == ("VLLM/gpu-b/Qwen3-32B",)


def test_the_preferred_model_owns_the_shared_names():
    names = assign_names([_source(1, "Tongyi-Qianwen", "default", "qwen-plus"), _source(2, "OpenAI-API-Compatible", "intranet", "qwen-plus", preferred=True)])

    assert names[_id(2)][0] == "qwen-plus"
    assert names[_id(1)] == ("Tongyi-Qianwen/qwen-plus", "Tongyi-Qianwen/default/qwen-plus")


def test_an_alias_is_the_call_name_and_the_other_names_still_work():
    names = assign_names([_source(4, "VLLM", "gpu-a", "BAAI/bge-m3", alias="embed-default")])

    assert names[_id(4)] == ("embed-default", "BAAI/bge-m3", "VLLM/BAAI/bge-m3", "VLLM/gpu-a/BAAI/bge-m3")


def test_qualified_names_outrank_a_bare_name_that_looks_like_them():
    # A self-hosted model literally named like another provider's qualified name.
    names = assign_names([_source(1, "VLLM", "gpu-a", "Tongyi-Qianwen/qwen-plus"), _source(2, "Tongyi-Qianwen", "default", "qwen-plus")])

    assert "Tongyi-Qianwen/qwen-plus" in names[_id(2)]
    assert "Tongyi-Qianwen/qwen-plus" not in names[_id(1)]


def test_untouched_models_follow_the_owner_default():
    opened = build_directory([_registered(1)], {}, new_models_enabled=True)
    closed = build_directory([_registered(1)], {}, new_models_enabled=False)

    assert (opened.models[0].state, opened.models[0].enabled_by_default) == (CALLABLE, True)
    assert (closed.models[0].state, closed.models[0].enabled_by_default) == (CLOSED, True)


def test_a_switched_model_keeps_its_own_state_and_limits():
    directory = build_directory([_registered(1), _registered(2, "qwen-flash")], {_id(1): _setting(1, enabled=False), _id(2): _setting(2, rpm_limit=600)}, new_models_enabled=True)

    first, second = directory.models
    assert (first.state, first.enabled_by_default) == (CLOSED, False)
    assert (second.state, second.limits) == (CALLABLE, Limits(rpm=600))


@pytest.mark.parametrize(
    ("model", "reason"),
    [
        (_registered(1, relayable=False, available=False), "provider_not_supported"),
        (_registered(1, types=("ocr",), available=False), "endpoint_not_supported"),
        (_registered(1, available=False), "model_disabled"),
    ],
)
def test_models_the_gateway_cannot_serve_say_why_whatever_their_switch(model, reason):
    entry = build_directory([model], {_id(1): _setting(1, enabled=True)}, new_models_enabled=True).models[0]

    assert (entry.state, entry.reason) == (UNAVAILABLE, reason)


def test_servable_types_are_the_endpoints_that_serve_the_registered_capabilities():
    entry = build_directory([_registered(1, types=("image2text", "chat", "embedding", "rerank", "ocr"))], {}, new_models_enabled=True).models[0]

    assert entry.servable_types == ("chat", "embedding", "rerank")


def test_a_vision_only_registration_is_a_callable_chat_model():
    vision, other = build_directory([_registered(1, "qwen-vl", types=("image2text",)), _registered(2, "a-reader", types=("ocr",))], {}, new_models_enabled=True).models

    assert (vision.servable_types, vision.reason, vision.state) == (("chat",), None, CALLABLE)
    assert (other.servable_types, other.reason) == ((), "endpoint_not_supported")


@pytest.mark.parametrize("kind", ["speech2text", "tts"])
def test_a_speech_model_is_callable_where_the_gateway_relays_speech(kind):
    # Tongyi-Qianwen's speech models speak a protocol of DashScope's own.
    registered = [_registered(1, "heard", provider="OpenAI", types=(kind,)), _registered(2, "qwen3-flash", types=(kind,))]
    openai, dashscope = build_directory([replace(model, relay_types=relay_types(model.provider)) for model in registered], {}, new_models_enabled=True).models

    assert (openai.servable_types, openai.state) == ((kind,), CALLABLE)
    assert (dashscope.servable_types, dashscope.reason) == ((), "endpoint_not_supported")


def test_what_a_speech_model_is_called_with_is_read_from_litellms_list():
    listed = {
        "file-only": ["/v1/audio/transcriptions"],
        "live-only": ["/v1/realtime", "/v1/realtime/transcription_sessions"],
        "both": ["/v1/audio/transcriptions", "/v1/realtime/transcription_sessions"],
    }
    table = PriceTable({name: {"litellm_provider": "openai", "supported_endpoints": paths} for name, paths in listed.items()})

    assert transcription_endpoints("OpenAI", "file-only", table) == ("audio.transcriptions",)
    assert transcription_endpoints("OpenAI", "live-only", table) == ("realtime",)
    assert transcription_endpoints("OpenAI", "both", table) == ("audio.transcriptions", "realtime")
    # Nothing is listed for a model of the owner's own, and no other service was found to have such sessions.
    assert transcription_endpoints("OpenAI", "a-model-of-next-year", table) == transcription_endpoints("VLLM", "both", table) == ("audio.transcriptions",)


def test_a_model_is_listed_with_every_endpoint_it_can_be_called_on():
    registered = [
        _registered(1, "gpt-next", provider="OpenAI", types=("chat", "image2text")),
        _registered(2, "claude-next", provider="Anthropic"),
        _registered(3, "gpt-image", provider="OpenAI", types=("image_generation",)),
        _registered(4, "seedream", provider="VolcEngine", types=("image_generation",)),
        _registered(5, "omni", provider="Xinference", types=("embedding", "rerank", "speech2text", "tts")),
        _registered(6, "read-text", types=("ocr",)),
    ]
    directory = build_directory([replace(model, relay_types=relay_types(model.provider)) for model in registered], {}, new_models_enabled=True)

    assert {model.model_name: model_endpoints(model) for model in directory.models} == {
        "gpt-next": ("chat.completions", "messages", "responses"),
        "claude-next": ("messages",),
        "gpt-image": ("images.generations", "images.edits"),
        "seedream": ("images.generations",),
        "omni": ("embeddings", "rerank", "audio.transcriptions", "audio.speech"),
        "read-text": (),
    }


def test_every_endpoint_a_model_can_be_listed_with_is_one_the_gateway_has():
    registered = [
        _registered(number, name, provider=provider, types=tuple(sorted(relay_types(provider))))
        for number, (provider, name) in enumerate([*((provider, "a-model") for provider in sorted(RELAY_FACTORIES)), ("OpenAI", "gpt-live-transcribe")], start=1)
    ]
    directory = build_directory([replace(model, relay_types=relay_types(model.provider)) for model in registered], {}, new_models_enabled=True)

    listed = {endpoint_path(name) for model in directory.models for name in model_endpoints(model)}

    # Between them the providers use every kind of endpoint, the one for live audio included.
    assert {"/v1/chat/completions", "/v1/messages", "/v1/embeddings", "/v1/rerank", "/v1/images/edits", "/v1/videos", "/v1/audio/speech", "/v1/realtime"} <= listed
    # A store with no database behind it: the app is built, not started.
    app = create_app(store=SqlGatewayStore(async_sessionmaker()), config=ModelGatewayConfig(**QUIET))
    assert listed <= {getattr(route, "path", None) for route in app.routes}


def test_a_model_reads_images_when_registered_so_or_listed_so_by_litellm():
    table = PriceTable(
        {
            "gpt-4o": {"litellm_provider": "openai", "supports_vision": True},
            "gpt-3.5-turbo": {"litellm_provider": "openai"},
            "gpt-image-2": {"litellm_provider": "openai", "mode": "image_generation", "supports_vision": True},
        }
    )
    registered, listed, plain, self_hosted, image = build_directory(
        [
            _registered(1, "qwen-vl", types=("image2text", "chat")),
            _registered(2, "gpt-4o", provider="OpenAI"),
            _registered(3, "gpt-3.5-turbo", provider="OpenAI"),
            _registered(4, "gpt-4o", provider="VLLM"),
            # Listed as reading images for the ones it edits; the gateway relays its generations, which are text in.
            _registered(5, "gpt-image-2", provider="OpenAI", types=("image_generation",)),
        ],
        {},
        new_models_enabled=True,
    ).models

    assert [supports_vision(model, table) for model in (registered, listed, plain, self_hosted, image)] == [True, True, False, False, False]


def test_lookup_answers_every_name_and_marks_shared_names():
    directory = build_directory([_registered(1), _registered(2, provider="OpenAI-API-Compatible", instance="intranet")], {}, new_models_enabled=True)

    assert directory.lookup("qwen-plus").model_id == _id(1)  # type: ignore[union-attr]
    assert directory.lookup("OpenAI-API-Compatible/qwen-plus").model_id == _id(2)  # type: ignore[union-attr]
    assert directory.lookup("gpt-4o") is None
    assert all(model.shares_name for model in directory.models)


def test_a_key_may_use_listed_models_whole_connections_or_everything():
    narrow = Caller(key_id="k", tenant_id="t", key_name="n", allow_all_models=False, allowed_model_ids=frozenset({_id(1)}), allowed_instance_ids=frozenset({"gpu-a"}))
    everything = Caller(key_id="k", tenant_id="t", key_name="n", allow_all_models=True)
    nothing = Caller(key_id="k", tenant_id="t", key_name="n", allow_all_models=False)

    assert narrow.may_use(_id(1), "elsewhere") and narrow.may_use(_id(5), "gpu-a")
    assert not narrow.may_use(_id(5), "elsewhere")
    assert everything.may_use(_id(5), "elsewhere")
    assert not nothing.may_use(_id(1), "gpu-a")


def test_a_capability_outside_the_providers_relay_rule_is_not_servable():
    from dataclasses import replace

    chat_only = frozenset({"chat"})
    both = replace(_registered(1, "glm-4-plus", provider="ZHIPU-AI", types=("chat", "embedding")), relay_types=chat_only)
    embedding = replace(_registered(2, "embedding-3", provider="ZHIPU-AI", types=("embedding",)), relay_types=chat_only)
    directory = build_directory([both, embedding], {}, True)

    assert directory.models[0].servable_types == ("chat",)
    assert directory.models[0].reason is None
    assert directory.models[1].servable_types == ()
    assert directory.models[1].reason == "endpoint_not_supported"


def _deployment_ids(directory, name: str) -> list[str]:
    return [model.model_id for model in directory.deployments(name)]


def test_models_sharing_a_name_are_its_deployments_owner_first():
    directory = build_directory(
        [_registered(1), _registered(2, provider="OpenAI-API-Compatible", instance="intranet"), _registered(3, instance="intl"), _registered(4, "qwen-flash")],
        {},
        new_models_enabled=True,
    )

    assert _deployment_ids(directory, "qwen-plus") == [_id(1), _id(2), _id(3)]
    # The provider-qualified name covers that provider's connections only.
    assert _deployment_ids(directory, "Tongyi-Qianwen/qwen-plus") == [_id(1), _id(3)]
    # The connection-qualified name always means one model.
    assert _deployment_ids(directory, "Tongyi-Qianwen/intl/qwen-plus") == [_id(3)]
    assert _deployment_ids(directory, "qwen-flash") == [_id(4)]
    assert _deployment_ids(directory, "gpt-4o") == []


def test_models_given_the_same_alias_are_deployments_of_that_alias():
    directory = build_directory(
        [_registered(1, "qwen-plus"), _registered(2, "glm-4-flash", provider="ZHIPU-AI")],
        {_id(1): _setting(1, alias="fast"), _id(2): _setting(2, alias="fast", weight=3, deployment_order=2)},
        new_models_enabled=True,
    )

    assert _deployment_ids(directory, "fast") == [_id(1), _id(2)]
    assert _deployment_ids(directory, "glm-4-flash") == [_id(2)]
    first, second = directory.models
    assert (first.weight, first.order) == (1, None)
    assert (second.weight, second.order) == (3, 2)
    # The alias is listed under its owner; the other model keeps its own call name.
    assert (first.call_name, second.call_name) == ("fast", "glm-4-flash")


def test_an_alias_does_not_pull_in_models_that_merely_have_that_bare_name():
    directory = build_directory([_registered(1, "qwen-plus"), _registered(2, "qwen-max")], {_id(2): _setting(2, alias="qwen-plus")}, new_models_enabled=True)

    # The alias outranks the bare name, so the name means the aliased model alone.
    assert _deployment_ids(directory, "qwen-plus") == [_id(2)]
    assert _deployment_ids(directory, "Tongyi-Qianwen/qwen-plus") == [_id(1)]


def test_pools_count_only_the_models_that_can_serve():
    directory = build_directory(
        [_registered(1), _registered(2, instance="intl"), _registered(3, instance="closed"), _registered(4, "qwen-flash")],
        {_id(3): _setting(3, enabled=False)},
        new_models_enabled=True,
    )

    first, second, third, alone = directory.models
    assert first.pools == (("Tongyi-Qianwen/qwen-plus", 2), ("qwen-plus", 2))
    assert second.pools == first.pools
    assert third.pools == () and alone.pools == ()


def test_a_name_that_is_no_model_stands_for_the_model_of_the_first_rule_that_matches():
    """Claude Code calls models by Claude names unless it is told others."""
    rules = [("claude-opus*", "qwen-max"), ("claude-*", "qwen-flash"), ("claude-haiku*", "qwen-max")]
    directory = build_directory([_registered(1, "qwen-max"), _registered(2, "qwen-flash")], {}, new_models_enabled=True, routes=rules)

    assert directory.routes == tuple(rules)
    assert directory.route("claude-opus-5-5") == "qwen-max"
    assert directory.route("Claude-Sonnet-5-5[1m]") == "qwen-flash"
    # The broader rule comes first, so the later one never decides.
    assert directory.route("claude-haiku-5-5") == "qwen-flash"
    assert directory.route("gpt-5") is None and directory.route("claude") is None
    assert build_directory([_registered(1)], {}, new_models_enabled=True).route("claude-opus-5-5") is None


def test_a_pattern_without_a_star_is_one_name_and_a_lone_star_is_every_name():
    directory = build_directory([_registered(1, "qwen-max")], {}, new_models_enabled=True, routes=[("gpt-5.5", "qwen-max"), ("*", "qwen-max")])
    exact = build_directory([_registered(1, "qwen-max")], {}, new_models_enabled=True, routes=[("gpt-5.5", "qwen-max")])

    assert exact.route("gpt-5.5") == "qwen-max" and exact.route("gpt-5x5") is None and exact.route("gpt-5.5-codex") is None
    assert directory.route("anything at all") == "qwen-max"
