"""The registered LongCat presets use context length, not the output budget."""

from api.db.provider_catalog import model_ranks, public_factories
from api.db.services.model_provider_service import public_catalog
from core.llm import ChatModel


def test_longcat_inventory_is_scoped_to_its_own_factory() -> None:
    (factory,) = (entry for entry in public_factories() if entry["name"] == "LongCat")
    (model,) = factory["llm"]
    assert model["llm_name"] == "LongCat-2.0"
    assert model["mdl_type"] == "chat" and model["is_tools"] is True
    assert model["max_tokens"] == 1_048_576
    assert {name for provider, name in model_ranks() if provider == "LongCat"} == {"LongCat-2.0"}
    assert "LongCat" in ChatModel
    (candidate,) = public_catalog("LongCat")
    assert candidate.model_name == model["llm_name"] and candidate.max_tokens == model["max_tokens"]
    assert candidate.model_types == ["chat"] and candidate.is_tools is True
