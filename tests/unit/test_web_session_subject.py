"""Web session JWTs name the platform ``User.id``; an email is never a session subject."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from starlette.requests import Request

import api.apps as apps
from api.db import UserAccountKind
from api.db.db_models import User
from api.db.services.user_service import UserService
from api.utils.api_utils import SDKAuthError, async_current_tenant_id, async_current_user, current_tenant_id, session_subject
from api.utils.web_session import SessionLoginManager, new_session_marker, session_id, session_matches


def _request(authorization: str) -> Request:
    return Request({"type": "http", "headers": [(b"authorization", authorization.encode())]})


def _user(access_token: str = "session:" + "a" * 32) -> User:
    return User(id="a1b2c3", nickname="Feishu only", email=None, password=None, account_kind=UserAccountKind.EXTERNAL.value, access_token=access_token, status="1")


def test_session_token_subject_is_the_user_id() -> None:
    assert apps.manager._get_payload(apps.create_session_token("a1b2c3", marker=_user().access_token))["sub"] == "a1b2c3"


def test_session_token_requires_a_user_id() -> None:
    with pytest.raises(ValueError):
        apps.create_session_token("", marker=new_session_marker())


def test_expired_session_token_is_rejected() -> None:
    with pytest.raises(HTTPException):
        apps.manager._get_payload(apps.create_session_token("a1b2c3", marker=new_session_marker(), expires=timedelta(seconds=-1)))


def test_session_subject_returns_the_user_id() -> None:
    assert session_subject({"sub": "a1b2c3", "exp": 1}) == "a1b2c3"


@pytest.mark.parametrize("payload", [None, [], {}, {"sub": None}, {"sub": 42}, {"sub": ""}, {"sub": " a1b2c3"}, {"sub": "a1b2c3\n"}, {"sub": "x" * 65}])
def test_session_subject_fails_closed_on_malformed_subjects(payload: object) -> None:
    assert session_subject(payload) is None


def test_load_user_looks_the_subject_up_by_id(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    user = _user()

    def query_session_user(cls: type[UserService], db: Session, user_id: str) -> User:
        seen.append(user_id)
        return user

    monkeypatch.setattr(UserService, "query_session_user", classmethod(query_session_user))
    with Session() as db:
        assert apps.load_user("a1b2c3", db) is user
    assert seen == ["a1b2c3"]


def test_load_user_rejects_a_logged_out_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(UserService, "query_session_user", classmethod(lambda cls, db, user_id: _user("INVALID_logged-out")))
    with Session() as db:
        assert apps.load_user("a1b2c3", db) is None


async def test_sensitive_word_middleware_resolves_the_session_user_by_id(monkeypatch: pytest.MonkeyPatch) -> None:
    import jwt

    import api.db.db_models as db_models
    import api.middleware.sensitive_word_middleware as sensitive_word_middleware
    from api.middleware.sensitive_word_middleware import SensitiveWordFilterMiddleware

    seen: list[str] = []

    def query_session_user(cls: type[UserService], db: Session, user_id: str) -> User:
        seen.append(user_id)
        return _user()

    # The middleware decodes with the secret current at call time, while
    # `apps.manager` keeps the one from import; other tests re-run
    # `init_settings()` and change it. Pin one secret for both sides here.
    secret = "session-subject-test-secret"
    monkeypatch.setattr(sensitive_word_middleware, "settings", SimpleNamespace(SECRET_KEY=secret))
    monkeypatch.setattr(db_models, "SessionLocal", Session)
    monkeypatch.setattr(UserService, "query_session_user", classmethod(query_session_user))
    middleware = SensitiveWordFilterMiddleware(app=None)
    token = jwt.encode({"sub": "a1b2c3", "jti": session_id(_user().access_token), "exp": datetime.now(UTC) + timedelta(minutes=5)}, secret, algorithm="HS256")
    request = _request("Bearer " + token)
    assert await middleware._get_user_info(request) == {"id": "a1b2c3", "email": None}
    assert seen == ["a1b2c3"]


def test_current_tenant_id_hands_the_subject_to_the_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def load_user(user_id: str, db: Session) -> User:
        seen.append(user_id)
        return _user()

    monkeypatch.setattr(apps, "load_user", load_user)
    with Session() as db:
        assert current_tenant_id(_request("Bearer " + apps.create_session_token("a1b2c3", marker=_user().access_token)), db) == "a1b2c3"
    assert seen == ["a1b2c3"]


async def test_new_login_permanently_rejects_old_session_across_dependencies(monkeypatch: pytest.MonkeyPatch, async_db: AsyncSession) -> None:
    user = _user("legacy")
    monkeypatch.setattr(UserService, "query_session_user", classmethod(lambda *_: user))
    monkeypatch.setattr(apps, "SessionLocal", Session)
    legacy = _request("Bearer " + apps.manager.create_access_token(data={"sub": user.id}))
    assert (await apps.manager(legacy)).id == user.id

    user.access_token = new_session_marker()
    token = apps.create_session_token(user.id, marker=user.access_token)
    claims = apps.manager._get_payload(token)
    assert claims["jti"] == session_id(user.access_token) and user.access_token not in str(claims)
    current = _request("Bearer " + token)
    assert (await apps.manager(current)).id == user.id
    assert await async_current_tenant_id(current, async_db) == user.id
    for marker in ("INVALID_logout", new_session_marker()):
        user.access_token = marker
        for request in (legacy, current):
            with pytest.raises(HTTPException):
                await apps.manager(request)
            with pytest.raises(SDKAuthError):
                current_tenant_id(request, async_db.sync_session)
            with pytest.raises(SDKAuthError):
                await async_current_tenant_id(request, async_db)
            with pytest.raises(HTTPException):
                await async_current_user(request, async_db)


def test_legacy_session_migration_does_not_accept_mixed_claims() -> None:
    marker = new_session_marker()
    assert session_matches("legacy", {})
    assert not session_matches("legacy", {"jti": session_id(marker)})
    assert not session_matches(marker, {})
    assert not session_matches(marker, {"jti": "字"})
    assert not session_matches("INVALID_x", {})
    with pytest.raises(ValueError):
        session_id("INVALID_x")


async def test_sqladmin_logout_can_only_invalidate_the_matching_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import MagicMock

    import api.admin.admin_auth as module

    admin = module.AdminAuth(secret_key="session-cookie-test-only")
    user = _user()
    user.is_active = user.is_superuser = True
    db = MagicMock()
    db.__enter__.return_value = db
    db.get.return_value = user
    db.query.return_value.filter.return_value.first.return_value = user
    monkeypatch.setattr(module, "SessionLocal", lambda: db)
    cookie = {"admin_user_id": user.id, "jti": session_id(user.access_token)}
    request = Request({"type": "http", "session": cookie.copy()})
    assert await admin.authenticate(request)
    assert await admin.logout(request)
    db.commit.assert_called_once()
    assert not request.session and user.access_token.startswith("INVALID_")
    assert not await admin.authenticate(Request({"type": "http", "session": cookie.copy()}))
    later_marker = user.access_token = new_session_marker()
    assert await admin.logout(Request({"type": "http", "session": cookie.copy()}))
    assert user.access_token == later_marker
    db.commit.assert_called_once()


@pytest.mark.parametrize("claims", [{"sub": "valid"}, {"sub": "valid", "exp": None}, {"sub": "valid", "exp": []}])
def test_session_requires_a_valid_expiry(claims: dict[str, object]) -> None:
    import jwt

    secret = "session-expiry-test-only-signing-key"
    manager = SessionLoginManager(secret, token_url="/auth/token")
    with pytest.raises(HTTPException):
        manager._get_payload(jwt.encode(claims, secret, algorithm="HS256"))
