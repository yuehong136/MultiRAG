"""System key aliases return the dates of the committed credential, including first-use beta repair."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa

from api.db.db_models import APIToken
from tests.integration.test_agent_lifecycle_source_contracts import evidence as evidence
from tests.integration.test_agent_lifecycle_source_contracts import source_env as source_env


@pytest.mark.parametrize("alias", ["keys", "tokens"])
def test_system_token_dates_match_committed_rows(source_env: dict[str, Any], alias: str) -> None:
    client = source_env["client"]
    sessions = source_env["sessions"]
    owner, other, _ = source_env["owners"]
    path = "/api/v1/system/" + alias
    legacy, hidden = uuid4().hex, uuid4().hex
    with sessions() as db:
        db.add(APIToken(tenant_id=owner, name="legacy", token=legacy, beta=None, update_date=datetime(2001, 1, 1), update_time=978307200000))
        db.add(APIToken(tenant_id=owner, name="private", token=hidden, source="search_detail"))
        db.add(APIToken(tenant_id=other, name="other", token=legacy))
        db.commit()

    def check_dates(payload: dict[str, Any]) -> None:
        assert payload["tenant_id"] == owner
        with sessions() as reader:
            row = reader.get(APIToken, (owner, payload["token"]))
            assert row is not None
            assert row.beta and row.beta == payload["beta"]
            assert payload["create_time"] == row.create_time
            assert payload["update_time"] == row.update_time
            assert datetime.fromisoformat(payload["create_date"]) == row.create_date
            assert datetime.fromisoformat(payload["update_date"]) == row.update_date

    response = client.post(path, json={"name": "Scoped key"})
    assert response.status_code == 200 and response.json()["retcode"] == 0
    created = response.json()["data"]
    check_dates(created)
    dates = []
    with ThreadPoolExecutor(max_workers=2) as requests:
        responses = list(requests.map(client.get, [path, path]))
    for response in [*responses, client.get(path)]:
        assert response.status_code == 200 and response.json()["retcode"] == 0
        rows = response.json()["data"]
        assert len(rows) == 2
        assert {item["name"] for item in rows} == {"legacy", "Scoped key"}
        for item in rows:
            check_dates(item)
        dates.append({item["name"]: (item["create_date"], item["update_date"]) for item in rows})
    assert dates[0] == dates[1] == dates[2]
    assert client.post(path, headers={"Authorization": "Bearer invalid"}).status_code == 401
    with sessions() as db:
        assert db.scalar(sa.select(sa.func.count()).select_from(APIToken)) == 4
        assert db.get(APIToken, (other, legacy)).beta is None
        assert db.get(APIToken, (owner, hidden)).beta is None
