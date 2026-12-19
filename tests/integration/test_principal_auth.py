"""Real PostgreSQL evidence tests for the EIM-P1 legacy owner adapter."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.db import UserAccountKind, UserTenantRole
from api.db.db_models import APIToken, Tenant, User, UserTenant
from api.identity.legacy_owner import principal_from_legacy_owner_context
from api.identity.principal import AuthenticationSource
from api.utils.api_utils import SDKAuthError, _beta_token_tenant
from common.constants import StatusEnum

pytestmark = pytest.mark.integration


def _tenant(tenant_id: str, name: str) -> Tenant:
    return Tenant(
        id=tenant_id,
        name=name,
        llm_id="test-llm",
        embd_id="test-embedding",
        asr_id="test-asr",
        img2txt_id="test-image",
        parser_ids="naive",
        status=StatusEnum.VALID.value,
    )


def _membership(user_id: str, tenant_id: str) -> UserTenant:
    return UserTenant(
        id=uuid.uuid4().hex,
        user_id=user_id,
        tenant_id=tenant_id,
        role=UserTenantRole.OWNER.value,
        invited_by=user_id,
        status=StatusEnum.VALID.value,
    )


def test_beta_auth_uses_request_transaction_without_global_sessions(bootstrapped_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    tenant_id, token, beta = (uuid.uuid4().hex for _ in range(3))

    def forbidden_global_session(*args: object, **kwargs: object) -> None:
        raise AssertionError("Beta auth opened a separate database session")

    monkeypatch.setattr("api.db.db_models.SessionLocal", forbidden_global_session)
    with Session(bootstrapped_engine) as db:
        tenant = _tenant(tenant_id, "Uncommitted beta tenant")
        db.add(tenant)
        db.flush()
        db.add(APIToken(tenant_id=tenant_id, token=token, beta=beta, name="beta-session-test"))
        db.flush()
        assert _beta_token_tenant(db, "Bearer " + beta) == tenant_id
        tenant.status = "0"
        db.flush()
        with pytest.raises(SDKAuthError):
            _beta_token_tenant(db, "Bearer " + beta)
        db.rollback()
    with Session(bootstrapped_engine) as reader:
        assert reader.get(Tenant, tenant_id) is None
        assert reader.scalar(select(APIToken.token).where(APIToken.beta == beta)) is None


def test_web_session_subject_is_the_user_id_so_email_less_accounts_sign_in(bootstrapped_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    from common import resources

    monkeypatch.setitem(resources._state, "secret_key", "test-only-session-subject-key")
    from api.apps import create_session_token, manager
    from api.utils.api_utils import _principal_for_token

    external_id, local_id = uuid.uuid4().hex, uuid.uuid4().hex
    local_email = local_id + "@session-subject.test"
    connection = bootstrapped_engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection)
    try:
        external = User(
            id=external_id,
            nickname="Feishu only",
            email=None,
            password=None,
            account_kind=UserAccountKind.EXTERNAL.value,
            login_channel="feishu",
            access_token="session:" + uuid.uuid4().hex,
            status=StatusEnum.VALID.value,
        )
        local = User(
            id=local_id,
            nickname="Password user",
            email=local_email,
            password="unused",
            account_kind=UserAccountKind.LOCAL.value,
            access_token="session:" + uuid.uuid4().hex,
            status=StatusEnum.VALID.value,
        )
        session.add_all([external, local, _tenant(external_id, "External personal"), _tenant(local_id, "Local personal")])
        session.flush()
        session.add_all([_membership(external_id, external_id), _membership(local_id, local_id)])
        session.flush()

        principal = _principal_for_token(session, create_session_token(external_id, marker=external.access_token))
        assert principal.id == external_id
        assert principal.authentication.source is AuthenticationSource.WEB_SESSION
        assert _principal_for_token(session, create_session_token(local_id, marker=local.access_token)).id == local_id

        # An email never names a session, even when it belongs to a live account.
        with pytest.raises(HTTPException):
            _principal_for_token(session, manager.create_access_token(data={"sub": local_email}))

        previous = create_session_token(external_id, marker=external.access_token)
        external.access_token = "INVALID_logged-out"
        session.flush()
        with pytest.raises(HTTPException):
            _principal_for_token(session, previous)
    finally:
        session.close()
        if transaction.is_active:
            transaction.rollback()
        connection.close()


def test_legacy_owner_adapter_uses_one_live_personal_membership(
    bootstrapped_engine: Engine,
) -> None:
    user_id = uuid.uuid4().hex
    other_tenant_id = uuid.uuid4().hex
    validated_at = datetime(2026, 8, 12, 16, 0, tzinfo=UTC)

    connection = bootstrapped_engine.connect()
    transaction = connection.begin()
    session = Session(bind=connection)
    try:
        user = User(
            id=user_id,
            nickname="External user",
            email=None,
            password=None,
            account_kind=UserAccountKind.EXTERNAL.value,
            login_channel="feishu",
            is_authenticated=True,
            is_active=True,
            is_anonymous=False,
            status=StatusEnum.VALID.value,
        )
        session.add_all(
            [
                user,
                _tenant(user_id, "Personal owner tenant"),
                _tenant(other_tenant_id, "Another owned tenant"),
            ]
        )
        session.flush()
        session.add_all(
            [
                _membership(user_id, user_id),
                _membership(user_id, other_tenant_id),
            ]
        )
        session.flush()

        principal = principal_from_legacy_owner_context(
            session,
            user,
            AuthenticationSource.SDK_API_TOKEN,
            validated_at=validated_at,
        )

        assert principal is not None
        assert principal.id == user_id
        assert principal.tenant_id == user_id
        assert principal.authentication.validated_at == validated_at
        assert principal.authentication.authenticated_at is None

        # I6 makes the previously ambiguous state unrepresentable at the
        # database boundary.  The migration tests cover pre-I6 duplicate data.
        with pytest.raises(IntegrityError) as duplicate:
            with session.begin_nested():
                session.add(_membership(user_id, user_id))
                session.flush()
        assert duplicate.value.orig.diag.constraint_name == "uq_user_tenants_active_tenant_user"

        user.is_active = False
        assert (
            principal_from_legacy_owner_context(
                session,
                user,
                AuthenticationSource.SDK_API_TOKEN,
                validated_at=validated_at,
            )
            is None
        )
    finally:
        session.close()
        if transaction.is_active:
            transaction.rollback()
        connection.close()
