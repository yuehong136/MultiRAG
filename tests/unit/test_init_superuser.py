import asyncio
import threading
from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session

from api.db import init_data
from api.db.db_models import Tenant
from api.db.joint_services import user_account_service
from api.db.model_contract import ModelRegistration
from common.constants import LLMType


@pytest.mark.parametrize(
    "chat_model,embedding_model,outcome", [("chat-default", "embed-default", "ready"), ("", "", "ready"), ("chat-default", "embed-default", "refused"), ("chat-default", "embed-default", "silent")]
)
def test_superuser_model_probes_never_hold_or_fail_startup(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, chat_model: str, embedding_model: str, outcome: str) -> None:
    db = Mock(spec=Session)
    tenant = Tenant(id="startup-tenant", llm_id=chat_model, embd_id=embedding_model)
    assert "id" not in tenant.to_dict()
    monkeypatch.setattr(init_data.UserService, "query_user_onlywith_email", Mock(return_value=None))
    save = Mock()
    monkeypatch.setattr(init_data.UserService, "save", save)
    monkeypatch.setattr(user_account_service, "initialize_user_tenant", Mock(return_value=tenant))
    resolved: list[tuple[str, str, str]] = []
    probes: list[str] = []
    probe_loops: list[asyncio.AbstractEventLoop] = []
    workers: list[threading.Thread] = []
    release = threading.Event()

    def resolve(session: Session, tenant_id: str, model_type: str, model_name: str) -> dict[str, Any]:
        assert session is db
        assert db.commit.called
        resolved.append((tenant_id, model_type, model_name))
        return {"llm_factory": "Vendor", "llm_name": model_name, "api_key": "private-key", "api_base": "https://vendor.example/v1", "max_tokens": 100}

    async def verify(provider: str, key: str, base_url: str, declaration: ModelRegistration) -> dict[str, Any]:
        assert (provider, key, base_url) == ("Vendor", "private-key", "https://vendor.example/v1")
        probe_loops.append(asyncio.get_running_loop())
        workers.append(threading.current_thread())
        probes.append(declaration.model_name)
        if outcome == "refused":
            raise ValueError("private provider detail")
        if outcome == "silent":
            release.wait(30)  # A blocking SDK call, which no event loop can cancel.
        return {"verified": True}

    monkeypatch.setattr(init_data, "get_model_config_by_type_and_name", resolve)
    monkeypatch.setattr(init_data, "verify_model", verify)
    if outcome == "silent":
        monkeypatch.setattr(init_data, "MODEL_PROBE_SECONDS", 0.2)
    try:
        init_data.init_superuser(db, email="startup@example.test", password="fixture-password")
        assert [worker.is_alive() for worker in workers] == [outcome == "silent"] * len(probes)
    finally:
        release.set()
        for worker in workers:
            worker.join(10)
    expected = []
    if chat_model:
        expected.append((tenant.id, LLMType.CHAT.value, chat_model))
    if embedding_model:
        expected.append((tenant.id, LLMType.EMBEDDING.value, embedding_model))
    assert resolved == expected
    assert sorted(probes) == [item[2] for item in expected]
    assert all(loop.is_closed() for loop in probe_loops)
    assert save.call_args.kwargs["commit"] is False
    db.commit.assert_called_once_with()
    db.rollback.assert_not_called()
    said = {"refused": "failed its startup check", "silent": "did not answer within 0.2 seconds"}
    for kind in ("chat", "embedding"):
        for case, words in said.items():
            assert (f"Default {kind} model {words}" in caplog.text) == (case == outcome)
    assert all(secret not in caplog.text for secret in ("private-key", "private provider detail", "vendor.example"))
