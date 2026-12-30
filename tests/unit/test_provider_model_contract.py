"""Strict public instance/model inputs; legal zero and explicit empty selection."""

import pytest
from pydantic import ValidationError

from api.db.model_contract import DEFAULT_MODEL_FIELDS, MODEL_TYPE_BITS, DefaultModelInput, InstanceInput, InstancePatch, ModelRegistration, parse_model_id


def test_zero_context_and_empty_catalog_selection_are_explicit() -> None:
    model = ModelRegistration(model_name="ocr", model_types=["ocr"], max_tokens=0)
    assert model.max_tokens == 0
    assert InstanceInput(instance_name="local", api_key="", region="", model_ids=[]).model_ids == []
    assert DefaultModelInput(model_type="ocr", model_id="").model_id == ""


@pytest.mark.parametrize("patch", [{}, {"api_key": None}, {"status": None}, {"region": None}, {"api_key": "secret", "clear_api_key": True}, {"base_url": "https://user:secret@host"}])
def test_instance_patch_rejects_ambiguous_or_secret_urls(patch: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        InstancePatch(**patch)


@pytest.mark.parametrize("value", [False, 1.1, "1", -1, None])
def test_max_tokens_rejects_coercion(value: object) -> None:
    with pytest.raises(ValidationError):
        ModelRegistration(model_name="model", model_types=["chat"], max_tokens=value)


@pytest.mark.parametrize("types", [[], ["chat", "chat"], ["unknown"], ["CHAT"]])
def test_capability_contract_rejects_invalid_lists(types: list[str]) -> None:
    with pytest.raises(ValidationError):
        ModelRegistration(model_name="model", model_types=types, max_tokens=0)


@pytest.mark.parametrize("value", [1, "0", "-1", "+1", "1.0", "01", "9223372036854775808", "model:" + "b" * 32, "F" * 32, "org/model@instance@provider", None])
def test_model_references_reject_old_or_noncanonical_values(value: object) -> None:
    assert parse_model_id(value) is None
    with pytest.raises(ValidationError):
        DefaultModelInput(model_type="chat", model_id=value)


def test_registry_uses_canonical_opaque_model_ids() -> None:
    identifier = "a1" * 16
    assert parse_model_id(identifier) == identifier
    assert DefaultModelInput(model_type="chat", model_id=identifier).model_id == identifier
    assert InstancePatch(api_key="").api_key == ""


def test_remote_model_batch_keeps_explicit_selection_and_rejects_ambiguity() -> None:
    models = [{"model_name": name, "model_types": ["chat", "image2text"], "max_tokens": 0} for name in ("first", "second")]
    candidate = InstanceInput(instance_name="local", api_key="", model_ids=[], custom_models=models)
    assert candidate.model_ids == [] and [item.model_name for item in candidate.custom_models] == ["first", "second"]
    with pytest.raises(ValidationError):
        InstanceInput(instance_name="local", api_key="", model_ids=[], custom_models=[models[0], models[0]])
    with pytest.raises(ValidationError):
        InstanceInput(instance_name="local", api_key="", model_ids=[], custom_model=models[0], custom_models=[models[1]])
    with pytest.raises(ValidationError):
        InstanceInput(instance_name="local", api_key="", model_ids=[], custom_models=[{**models[0], "model_name": str(index)} for index in range(101)])


@pytest.mark.parametrize("name", [None, 42, "", " ", " leading", "trailing ", "a/b", "a@b", ".", "..", "invalid\x00name", "a" * 129])
def test_create_and_rename_validate_the_same_instance_name(name: object) -> None:
    for contract in (InstanceInput, InstancePatch):
        with pytest.raises(ValidationError):
            contract.model_validate({"instance_name": name, "api_key": "fixture"})


def test_rename_does_not_supply_a_credential_or_accept_model_aliases() -> None:
    assert InstancePatch(instance_name="备份 2").model_dump(exclude_unset=True) == {"instance_name": "备份 2"}
    for alias in ("llm_name", "model_name"):
        with pytest.raises(ValidationError):
            InstancePatch.model_validate({alias: "backup", "api_key": "fixture"})


def test_image_generation_is_a_capability_without_a_tenant_default() -> None:
    model = ModelRegistration(model_name="gpt-image-2", model_types=["image_generation"], max_tokens=0)
    assert model.model_types == ["image_generation"]
    # Every capability at once is still a valid declaration.
    assert len(ModelRegistration(model_name="all", model_types=list(MODEL_TYPE_BITS), max_tokens=0).model_types) == len(MODEL_TYPE_BITS)
    # An image model is named by the call that uses it; there is no tenant-wide default to set.
    with pytest.raises(ValidationError):
        DefaultModelInput(model_type="image_generation", model_id="")
    assert "image_generation" not in DEFAULT_MODEL_FIELDS


def test_capability_bits_stay_distinct_and_clear_of_the_bits_ragflow_has_taken() -> None:
    bits = list(MODEL_TYPE_BITS.values())
    assert all(bit > 0 and bit & (bit - 1) == 0 for bit in bits) and len(set(bits)) == len(bits)
    # RAGFlow's Go implementation uses 128 for ``decision`` and 256 for ``scoring``.
    assert MODEL_TYPE_BITS["image_generation"] not in {128, 256}
    assert MODEL_TYPE_BITS["image_generation"] > 256


def test_upstream_model_types_resolve_to_distinct_registered_capabilities() -> None:
    from common.app_config import UserDefaultLLMConfig
    from common.constants import LLMType

    assert LLMType("asr") is LLMType.ASR is LLMType.SPEECH2TEXT
    assert LLMType("vision") is LLMType.VISION is LLMType.IMAGE2TEXT
    entry = ModelRegistration.model_validate({"model_name": "dual", "model_types": ["vision", "asr"], "max_tokens": 1})
    assert entry.model_types == ["image2text", "speech2text"]
    old = UserDefaultLLMConfig(default_models={"image2text_model": "old"})
    both = UserDefaultLLMConfig(default_models={"image2text_model": "old", "vision_model": "new"})
    assert old.resolved_model("vision_model").model == "old"
    assert both.resolved_model("image2text_model").model == "new"
    assert both.resolved_model("vision_model").model == "new"


def test_ppio_registered_capabilities() -> None:
    import json
    from pathlib import Path

    from core.llm import ChatModel, EmbeddingModel, RerankModel

    configs = Path(__file__).resolve().parents[2] / "configs"
    catalog = next(row for row in json.loads((configs / "llm_factories.json").read_text())["factory_llm_infos"] if row["name"] == "PPIO")
    actual = {row["llm_name"]: row["mdl_type"] for row in catalog["llm"] if row["mdl_type"] != "chat"}
    assert actual == {"qwen/qwen3-embedding-8b": "embedding", "qwen/qwen3-embedding-0.6b": "embedding", "baai/bge-m3": "embedding", "baai/bge-reranker-v2-m3": "rerank"}
    provider = json.loads((configs / "models" / "ppio.json").read_text())
    assert {row["name"]: row["model_types"][0] for row in provider["models"] if "chat" not in row["model_types"]} == actual
    for registry in (ChatModel, EmbeddingModel, RerankModel):
        assert "PPIO" in registry
    for url in [None, "https://private.invalid/v3/openai"]:
        for registry, endpoint in [(EmbeddingModel, "embeddings"), (RerankModel, "rerank")]:
            root = url or catalog["url"]
            assert registry["PPIO"]("fixture", "model", url).base_url == f"{root}/{endpoint}"
            assert registry["PPIO"]("fixture", "model", f"{root}/{endpoint}").base_url == f"{root}/{endpoint}"


def test_single_registration_ignores_only_unrecognized_capability_names() -> None:
    from api.db.model_contract import AddModelInput, InstanceModelInput

    declaration = {"model_name": "unknown", "max_tokens": 0}
    assert AddModelInput.model_validate(declaration).model_types == []
    for values, want in [([], []), (["", "unknown"], []), (["asr", "future", "chat"], ["speech2text", "chat"])]:
        payload = {**declaration, "model_type": values}
        assert AddModelInput.model_validate(payload).model_types == want
        with pytest.raises(ValidationError):
            InstanceModelInput.model_validate(payload)
    for invalid in (None, "chat", 42, ["chat", None], [False], ["asr", "speech2text"]):
        with pytest.raises(ValidationError):
            AddModelInput.model_validate({**declaration, "model_type": invalid})
    with pytest.raises(ValidationError):
        AddModelInput.model_validate({**declaration, "model_types": ["chat"]})
