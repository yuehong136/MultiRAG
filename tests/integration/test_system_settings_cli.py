"""Check settings authorization on a registered FastAPI listener and scratch SQL."""

import base64
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import pytest
import requests
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from api.db.db_models import SystemSettings, User
from tests.integration.test_agent_db_probe_transition import bootstrapped_engine as bootstrapped_engine
from tests.support.agent_update_release import release_api as release_api


def test_settings_require_active_admin_session_and_commit_only_valid_updates(release_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = release_api
    admin_id = env["owners"][0]
    prefix = uuid4().hex + "."
    base = env["base"] + "/api/v1/system/"
    headers = {"Authorization": "Bearer " + env["jwts"][0]}
    name = prefix + "literal_%a"
    canary = "private-c-" + uuid4().hex
    monkeypatch.setenv("UNLISTED_ENV", canary)

    def setting_path(key: str) -> str:
        return base + "variables/" + quote(base64.b64encode(key.encode()).decode(), safe="")

    def snapshot() -> dict[str, str]:
        with Session(env["engine"]) as db:
            return {row.name: row.value for row in db.scalars(select(SystemSettings).where(SystemSettings.name.startswith(prefix, autoescape=True)))}

    with Session(env["engine"]) as db:
        db.execute(update(User).where(User.id == admin_id).values(is_superuser=True))
        db.commit()
    try:
        for credential, status in (("", 401), (env["jwts"][1], 403), (env["keys"][0], 403)):
            denied = {"Authorization": "Bearer " + credential} if credential else {}
            for suffix in ["config/log", "environments", "variables"]:
                assert requests.get(base + suffix, headers=denied, timeout=10).status_code == status
            response = requests.put(base + "variables", json={"var_name": name, "var_value": canary}, headers=denied, timeout=10)
            assert response.status_code == status and canary not in response.text
            assert not snapshot()

        for key, value in [(name, ""), (prefix + "literalXXa", "other"), (prefix + "password", canary), (prefix + "flag.enabled", "false")]:
            response = requests.put(base + "variables", json={"var_name": key, "var_value": value}, headers=headers, timeout=10)
            assert response.json()["retcode"] == 0 and canary not in response.text
            assert snapshot()[key] == value
        for key in [name, prefix + "literal_%"]:
            data = requests.get(setting_path(key), headers=headers, timeout=10).json()["data"]
            assert [(row["name"], row["value"]) for row in data] == [(name, "")]
        before = snapshot()
        response = requests.get(base + "variables", headers=headers, timeout=10)
        assert response.json()["retcode"] == 0 and canary not in response.text
        assert requests.get(base + "variables?var_name=literal", headers=headers, timeout=10).status_code == 400
        assert requests.get(base + "variables/YR==", headers=headers, timeout=10).json()["retcode"] != 0
        for payload in [
            {"var_name": name},
            {"var_name": name, "var_value": 0, "secret": canary},
            {"var_name": prefix + "flag.enabled", "var_value": canary},
            {"var_name": "auth.feishu.app_secret", "var_value": canary},
        ]:
            response = requests.put(base + "variables", json=payload, headers=headers, timeout=10)
            assert response.status_code == 422 or response.json()["retcode"] != 0
            assert canary not in response.text
            assert snapshot() == before
        response = requests.get(base + "environments", headers=headers, timeout=10)
        assert {row["env"] for row in response.json()["data"]} == {"DOC_ENGINE", "DEFAULT_SUPERUSER_EMAIL", "DB_TYPE", "DEVICE", "STORAGE_IMPL"}
        assert canary not in response.text
    finally:
        with Session(env["engine"]) as db:
            db.execute(delete(SystemSettings).where(SystemSettings.name.startswith(prefix, autoescape=True)))
            db.execute(update(User).where(User.id == admin_id).values(is_superuser=False))
            db.commit()
        assert not snapshot()
