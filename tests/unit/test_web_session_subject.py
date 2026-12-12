"""Web session JWTs name the platform ``User.id``; an email is never a session subject."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session
from starlette.requests import Request

import api.apps as apps
from api.db import UserAccountKind
from api.db.db_models import User
from api.db.services.user_service import UserService
from api.utils.api_utils import current_tenant_id, session_subject


def _request(authorization: str) -> Request:
    return Request({"type": "http", "headers": [(b"authorization", authorization.encode())]})


def _user(access_token: str = "active-session") -> User:
    return User(id="a1b2c3", nickname="Feishu only", email=None, password=None, account_kind=UserAccountKind.EXTERNAL.value, access_token=access_token, status="1")


def test_session_token_subject_is_the_user_id() -> None:
    assert apps.manager._get_payload(apps.create_session_token("a1b2c3"))["sub"] == "a1b2c3"


def test_session_token_requires_a_user_id() -> None:
    with pytest.raises(ValueError):
        apps.create_session_token("")


def test_expired_session_token_is_rejected() -> None:
    with pytest.raises(HTTPException):
        apps.manager._get_payload(apps.create_session_token("a1b2c3", expires=timedelta(seconds=-1)))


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
    token = jwt.encode({"sub": "a1b2c3", "exp": datetime.now(UTC) + timedelta(minutes=5)}, secret, algorithm="HS256")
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
        assert current_tenant_id(_request("Bearer " + apps.create_session_token("a1b2c3")), db) == "a1b2c3"
    assert seen == ["a1b2c3"]
