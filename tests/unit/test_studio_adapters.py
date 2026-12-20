from decimal import Decimal
from typing import Any

import pytest

from api.db.services import studio_adapters as adapters
from api.db.services import studio_shoots as shoots
from api.db.services.studio_store import Actor
from api.media.studio_direction import Approval
from api.media.studio_protocol import StudioError
from common.app_config import CreativeStudioConfig, get_app_config
from tests.unit.test_studio_direction import MODEL, REFERENCE, spec

FLASH = "doubao-seedance-2-5-flash-261115"


def test_consent_cannot_be_inferred_or_expanded() -> None:
    request = spec(action="motion")
    adapter = adapters.Adapter({"llm_factory": "VolcEngine", "llm_name": FLASH}, None, "none")
    offer = adapters.price_offer(request, adapter, (1280, 720))
    assert offer["currency"] == "CNY" and offer["amount_micros"] == 38430 * 46
    body = Approval(direction=request, proof="a" * 64, max_calls=1, currency="CNY", budget_micros=offer["amount_micros"])
    with pytest.raises(StudioError, match="approval_required"):
        shoots.budget(offer, body)
    body.accept_metered = True
    shoots.budget(offer, body)
    changes: list[dict[str, Any]] = [{"max_calls": 2}, {"currency": "USD"}, {"budget_micros": 1}, {"budget_micros": None}]
    for update in changes:
        with pytest.raises(StudioError, match="budget_changed"):
            shoots.budget(offer, body.model_copy(update=update))
    body.currency = None
    body.budget_micros = None
    unknown = {**offer, "currency": None, "amount_micros": None, "basis": "unknown"}
    with pytest.raises(StudioError, match="approval_required"):
        shoots.budget(unknown, body)
    body.accept_unknown = True
    shoots.budget(unknown, body)
    assert adapters.micros(Decimal("0.0000001")) == 1


def test_operation_gates_are_on_registration_and_capability(monkeypatch: pytest.MonkeyPatch) -> None:
    actor = Actor("tenant", "member")
    flags = CreativeStudioConfig(enabled=frozenset(["tenant"]), trial_models={MODEL: frozenset(["mask", "whole", "pair", "ideas"])})
    monkeypatch.setattr(get_app_config(), "creative_studio", flags)
    assert adapters.routes(actor, MODEL, "VolcEngine", FLASH, ["video_generation"]) == ["pair"]
    assert adapters.routes(actor, MODEL, "OpenAI", "gpt-5.4-mini", ["chat"]) == []
    assert adapters.routes(actor, MODEL, "VolcEngine", "doubao-seedream-5-5-261028", ["image_generation"]) == ["whole"]
    assert adapters.routes(actor, REFERENCE, "OpenAI", "gpt-image-2.5-flare", ["image_generation"]) == []
    assert adapters.routes(actor, MODEL, "OpenAI", "gpt-image-2.5-flare", ["image_generation"]) == ["whole", "mask"]
    assert adapters.route_for(spec(action="motion", reference_ids=[REFERENCE])) == "references"
    assert adapters.route_for(spec(action="motion", use_last=True)) == "pair"
    assert adapters.route_for(spec(action="motion")) == "first"


@pytest.mark.parametrize(
    ("items", "expected"),
    [
        ([{"state": "complete"}, {"state": "stopped"}], "partial"),
        ([{"state": "complete"}, {"state": "sending"}], "uncertain"),
        ([{"state": "copying", "staged": {"key": "abc"}}], "recoverable"),
        ([{"state": "copying", "submitted": True, "tokens": 550}, {"state": "waiting"}], "uncertain"),
        ([{"state": "complete"}, {"state": "copying", "submitted": True}], "uncertain"),
        ([{"state": "copying", "submitted": False}], "stopped"),
        ([{"state": "submitted", "operation": "job"}], "recoverable"),
        ([{"state": "complete", "raw_id": "a"}], "complete"),
        ([{"state": "failed", "operation": "job"}], "failed"),
        ([{"state": "waiting"}], "stopped"),
    ],
)
def test_recovery_never_infers_that_submission_failed(items: list[dict[str, Any]], expected: str) -> None:
    assert shoots.closed(items) == expected
