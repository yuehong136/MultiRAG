"""The admin API invalidates only the caller's authenticated session on POST."""

from importlib import import_module
from typing import Any

from sqlalchemy import Engine, select, update

from api.db.db_models import User
from api.utils.web_session import new_session_marker, session_id
from tests.support.sandbox_admin import sandbox_admin_runtime as sandbox_admin_runtime


def test_admin_logout_invalidates_only_the_presented_session(sandbox_admin_runtime: tuple[Any, dict[str, dict[str, str]], Any, Engine]) -> None:
    client, headers, sessions, engine = sandbox_admin_runtime
    path = "/api/v1/admin/logout"
    verify = "/api/v1/admin/verify"
    manager = import_module("auth").admin_manager
    admin_id = "owned-sandbox-admin"

    def sign_in() -> tuple[str, dict[str, str]]:
        marker = new_session_marker()
        with sessions.begin() as db:
            db.execute(update(User).where(User.id == admin_id).values(access_token=marker))
        token = manager.create_access_token(data={"sub": admin_id, "jti": session_id(marker)})
        return marker, {"Authorization": f"Bearer {token}"}

    def stored(user_id: str = admin_id) -> str:
        with engine.connect() as reader:
            return reader.execute(select(User.access_token).where(User.id == user_id)).scalar_one()

    marker, current = sign_in()
    assert client.get(path, headers=current).status_code == 405
    assert client.post(path).status_code == 401
    assert client.post(path, headers=headers["user"]).status_code == 401
    assert stored("owned-sandbox-user") == "owned"
    assert stored() == marker
    assert client.get(verify, headers=current).json()["code"] == 0

    response = client.post(path, headers=current)
    assert response.status_code == 200
    assert response.json()["code"] == 0 and response.json()["data"] is True
    assert stored().startswith("INVALID_")
    assert client.get(verify, headers=current).status_code == 401
    fresh, replacement = sign_in()
    assert client.post(path, headers=current).status_code == 401
    assert stored() == fresh
    assert client.get(verify, headers=replacement).json()["code"] == 0
