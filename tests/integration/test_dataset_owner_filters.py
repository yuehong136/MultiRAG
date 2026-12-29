"""Dataset owner counts and paged filtering through the authenticated application."""

from typing import Any

from sqlalchemy import update

from api.db.db_models import Knowledgebase, User, UserTenant
from tests.support.dataset_management_http import management_api as management_api
from tests.support.dataset_management_http import request_api
from tests.support.dataset_owner_filters import owner_catalog as owner_catalog


def test_owner_filters_are_independent_of_the_current_page(owner_catalog: dict[str, Any]) -> None:
    env = owner_catalog
    actor, shared, other = env["users"]

    def request(**params: Any) -> dict[str, Any]:
        response = request_api(env, "GET", "/datasets", credential=env["keys"][0], params=params)
        assert response.status_code == 200
        result = response.json()
        assert result["code"] == 0
        return result

    expected = [
        {"id": actor, "label": "Studio", "count": 205},
        {"id": shared, "label": "Research", "count": 25},
    ]
    assert request(type="filter", keywords="unrelated", owner_ids=[other], page=99, page_size=1) == {"code": 0, "data": {"filter": {"owner": expected}, "total": 230}}
    first = request(orderby="update_time", page_size=100)
    assert first["total_datasets"] == 230
    assert len(first["data"]) == 100 and all(item["tenant_id"] == actor for item in first["data"])
    assert request(owner_ids=["", "  ", "\t"])["total_datasets"] == 230
    assert request(owner_ids=[" ", f" {other} "]) == {"code": 0, "data": [], "total_datasets": 0}
    scoped = request(owner_ids=[f" {shared} ", "", f"\t{shared}", other], page_size=10, page=3)
    assert scoped["total_datasets"] == 25 and len(scoped["data"]) == 5
    assert all(row["tenant_id"] == shared for row in scoped["data"])
    own = request(owner_ids=[actor], page=3, page_size=100)
    assert own["total_datasets"] == 205 and len(own["data"]) == 5
    assert all(item["tenant_id"] == actor for item in own["data"])
    team = request(owner_ids=[shared, shared, other], page_size=100)
    assert team["total_datasets"] == len(team["data"]) == 25
    assert {item["name"] for item in team["data"]} == {"Member notes", *(f"Team atlas {i:02d}" for i in range(24))}
    assert request(owner_ids=[other, "unavailable"]) == {"code": 0, "data": [], "total_datasets": 0}
    assert request(owner_ids=[actor, shared], keywords="atlas")["total_datasets"] == 24
    assert request(owner_ids=[actor + "," + shared], keywords="atlas")["total_datasets"] == 24
    assert request(owner_ids=[actor, shared], keywords="atlas", parser_id="non-matching")["total_datasets"] == 0
    assert request(owner_ids=[actor, shared])["total_datasets"] == 230

    with env["engine"].begin() as db:
        db.execute(update(User).where(User.id == shared).values(nickname="Studio"))
        db.execute(update(Knowledgebase).where(Knowledgebase.tenant_id == shared, Knowledgebase.name == "Team atlas 23").values(status="0"))
    assert request(type="filter")["data"]["filter"]["owner"] == [expected[0], {"id": shared, "label": "Studio", "count": 24}]
    with env["engine"].begin() as db:
        db.execute(update(User).where(User.id == shared).values(nickname=""))
    assert request(type="filter")["data"]["filter"]["owner"][1] == {"id": shared, "label": "", "count": 24}
    with env["engine"].begin() as db:
        db.execute(update(UserTenant).where(UserTenant.id == env["owner_member"]).values(status="0"))
    assert request(type="filter")["data"] == {"filter": {"owner": expected[:1]}, "total": 205}
    assert request(owner_ids=[shared])["total_datasets"] == 0


def test_owner_filters_require_membership_and_credentials(management_api: dict[str, Any]) -> None:
    env = management_api
    owner, _, admin = env["users"]
    params = {"type": "filter"}
    anonymous = request_api(env, "GET", "/datasets", params=params)
    assert anonymous.status_code == 401 or anonymous.json()["code"] != 0
    assert not anonymous.json().get("data")
    response = request_api(env, "GET", "/datasets", params=params, credential=env["jwt"][2])
    assert response.json()["data"] == {"filter": {"owner": [{"id": owner, "label": "HTTP scratch", "count": 2}]}, "total": 2}
    with env["engine"].begin() as db:
        db.execute(update(UserTenant).where(UserTenant.tenant_id == owner, UserTenant.user_id == admin).values(role="invite"))
    response = request_api(env, "GET", "/datasets", params=params, credential=env["jwt"][2])
    assert response.json() == {"code": 0, "data": {"filter": {"owner": []}, "total": 0}}
