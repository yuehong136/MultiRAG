"""Tests for the process and default-tenant bootstrap entry points."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.orm import Session

from api.db import init_data
from api.db.joint_services import user_account_service
from common import bootstrap


@pytest.fixture
def initialization_calls(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    calls: list[object] = []
    monkeypatch.setattr(bootstrap, "get_app_config", lambda: calls.append("config"))
    monkeypatch.setattr(bootstrap.observability, "init_otel", lambda: calls.append("observability"))
    monkeypatch.setattr(bootstrap.resources, "init_resources", lambda *, force: calls.append(("resources", force)))
    return calls


def test_ensure_initialized_keeps_default_resource_initialization(initialization_calls: list[object]) -> None:
    bootstrap.ensure_initialized()

    assert initialization_calls == ["config", "observability", ("resources", False)]


def test_ensure_initialized_preserves_positional_force(initialization_calls: list[object]) -> None:
    bootstrap.ensure_initialized(True)

    assert initialization_calls == ["config", "observability", ("resources", True)]


def test_ensure_initialized_can_skip_stateful_resources(initialization_calls: list[object]) -> None:
    bootstrap.ensure_initialized(force=True, initialize_resources=False)

    assert initialization_calls == ["config", "observability"]


def test_superuser_probes_models_under_the_initialized_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    db = MagicMock(spec=Session)
    tenant = {"tenant_id": "startup-tenant", "llm_id": "configured-chat", "embd_id": "configured-embedding"}
    monkeypatch.setattr(init_data.UserService, "query_user_onlywith_email", lambda *_: None)
    monkeypatch.setattr(init_data.UserService, "save", MagicMock())
    monkeypatch.setattr(user_account_service, "initialize_user_tenant", lambda *_: SimpleNamespace(to_dict=lambda: tenant))
    find_model = MagicMock(side_effect=lambda _db, _tenant, _kind, name: {"llm_factory": "Vendor", "llm_name": name, "api_key": "key", "api_base": None, "max_tokens": 100})
    verify = AsyncMock(return_value={"verified": True})
    monkeypatch.setattr(init_data, "get_model_config_by_type_and_name", find_model)
    monkeypatch.setattr(init_data, "verify_model", verify)

    init_data.init_superuser(db, email="bootstrap@example.test", password="fixture-password")

    db.commit.assert_called_once()
    assert [call.args[1:] for call in find_model.call_args_list] == [
        ("startup-tenant", "chat", "configured-chat"),
        ("startup-tenant", "embedding", "configured-embedding"),
    ]
    assert [call.args[:3] for call in verify.await_args_list] == [("Vendor", "key", "")] * 2
    assert sorted((call.args[3].model_name, call.args[3].model_types) for call in verify.await_args_list) == [("configured-chat", ["chat"]), ("configured-embedding", ["embedding"])]
