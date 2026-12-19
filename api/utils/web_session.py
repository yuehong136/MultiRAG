"""Session versions shared by the API, admin JWTs and SQLAdmin."""

from hashlib import sha256
from secrets import compare_digest
from typing import Any
from uuid import uuid4

from fastapi_login import LoginManager

_PREFIX = "session:"


def new_session_marker() -> str:
    return _PREFIX + uuid4().hex


def session_id(marker: str | None) -> str:
    """Only the fingerprint travels in the signed credential."""
    if not marker or not marker.startswith(_PREFIX) or marker == _PREFIX:
        raise ValueError("A new session requires a fresh marker")
    return sha256(marker.encode()).hexdigest()


def session_matches(marker: str | None, claims: dict[str, Any]) -> bool:
    if marker and marker.startswith("INVALID_"):
        return False
    if not marker or not marker.startswith(_PREFIX):
        # Previously signed sessions expire in one day. Once a login rotates
        # the stored marker, an old credential can never authenticate again.
        return "jti" not in claims
    jti = claims.get("jti")
    return marker != _PREFIX and isinstance(jti, str) and jti.isascii() and compare_digest(jti, session_id(marker))


class SessionLoginManager(LoginManager):
    """Keep FastAPI-Login's signature, expiry and subject checks before binding."""

    def _get_payload(self, token: str) -> dict[str, Any]:
        try:
            payload = super()._get_payload(token)
        except (TypeError, OverflowError):
            # A signed but malformed numeric date must fail as unauthenticated.
            raise self.not_authenticated_exception from None
        if "exp" not in payload:
            raise self.not_authenticated_exception
        return payload

    async def _get_current_user(self, payload: dict[str, Any]) -> Any:
        user = await super()._get_current_user(payload)
        if not session_matches(user.access_token, payload):
            raise self.not_authenticated_exception
        return user
