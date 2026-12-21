"""Real HTTP concurrency, scope and old editor paths with a revoked membership."""

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from api.db.db_models import StudioBranch, StudioCheckout, StudioMember, StudioRevision, UserTenant
from common.app_config import get_app_config
from tests.integration.test_creative_assets import picture
from tests.support.creative_studio import key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources
from tests.support.studio_team import Team

pytestmark = pytest.mark.integration


def test_shared_inbox_is_independent_of_personal_tools(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s = Team(image_http_api, monkeypatch)
    s.admit()
    flags = get_app_config().creative_studio
    assert s.data("GET", "/creative/capabilities", actor="normal") == {"enabled": False, "shared_inbox": True}
    assert s.data("GET", "/creative/capabilities", actor="other")["shared_inbox"]
    assert not s.data("GET", "/creative/capabilities", actor="other")["collaboration"]
    flags.collaboration = frozenset([s.ids["normal"]])
    assert not s.data("GET", "/creative/capabilities")["shared_inbox"]
    assert not s.data("GET", "/creative/team/inbox", actor="normal")["items"]
    flags.collaboration = frozenset({"*"})
    assert s.data("GET", "/creative/capabilities", actor="normal")["shared_inbox"]
    assert len(s.data("GET", "/creative/team/inbox", actor="normal")["items"]) == 1
    flags.production = frozenset([s.ids["other"]])
    assert s.data("GET", "/creative/capabilities", actor="normal")["shared_inbox"]
    assert not s.data("GET", "/creative/team/inbox", actor="normal")["items"]
    flags.production = flags.enabled = frozenset({"*"})
    assert len(s.data("GET", "/creative/team/inbox", actor="normal")["items"]) == 1
    flags.collaboration = frozenset()
    assert not s.data("GET", "/creative/capabilities", actor="normal")["shared_inbox"]
    assert not s.data("GET", "/creative/team/inbox", actor="normal")["items"]


def test_team_projection(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s = Team(image_http_api, monkeypatch)
    assert s.data("GET", "/creative/capabilities")["collaboration"]
    assert not s.data("GET", "/creative/capabilities", actor="normal")["enabled"]
    s.request("GET", s.team, 404, actor="normal")
    s.request("GET", s.team, 403, actor="api")
    assert {m["name"] for m in s.data("POST", s.team + "/directory", json={"search": ""})["items"]} == {"normal", "admin"}
    for role in ("invite", "inactive", "other", "owner", "outsider"):
        s.admit(role, expected=404)
    image = s.image()
    private = s.image()
    s.rev["document"]["board"]["layers"] = [{"id": key(), "kind": "image", "asset_id": image}]
    s.rev = s.save(s.path, s.rev)
    grant = s.admit()
    s.admit("admin", "approver")
    s.admit(expected=409)
    inbox = s.data("GET", "/creative/team/inbox", actor="normal")["items"]
    assert len(inbox) == 1 and inbox[0]["role"] == "editor"
    assert not s.data("GET", "/creative/team/inbox", actor="other")["items"]
    for suffix in ("/cut", "/media/" + image + "/poster"):
        s.request("GET", s.team + suffix, 403, actor="admin")
    s.request("POST", s.team + "/directory", 403, actor="normal", json={"search": ""})
    s.request("GET", s.path, 403, actor="normal")
    s.request("GET", s.team.replace(s.bid, key()), 404, actor="normal")
    cut = s.data("GET", s.team + "/cut", actor="normal")
    assert cut["capabilities"]["fps"] == 24 and cut["capabilities"]["collaboration"]
    assert not any(cut["capabilities"][feature] for feature in ("planner", "shoots", "production"))
    assert [v["id"] for v in cut["assets"]] == [image] and cut["history"][0]["parent_id"] is None
    assert "original" not in cut["assets"][0]["variants"]
    for suffix, code in ((private + "/poster", 404), (image + "/original", 422), (image + "/proxy", 200)):
        s.request("GET", s.team + "/media/" + suffix, code, actor="normal")
    doc = cut["revision"]["document"]
    doc["board"]["layers"][0]["locked"] = True
    s.request("POST", s.team + "/preview", 409, actor="normal", headers=s.headers, json={"label": "member lock", "document": doc})
    doc["board"]["layers"][0]["locked"] = False
    doc["board"]["layers"][0]["asset_id"] = private
    s.request("POST", s.team + "/preview", 404, actor="normal", headers=s.headers, json={"label": "unlisted", "document": doc})
    s.data("POST", s.team + f"/members/{grant}/revoke")
    s.request("GET", s.team + "/media/" + image + "/poster", 404, actor="normal")
    assert not s.data("GET", "/creative/team/inbox", actor="normal")["items"]
    with Session(s.env["engine"]) as db:
        assert db.get_one(StudioMember, grant).revoked_at


def test_editor_lease(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s = Team(image_http_api, monkeypatch)
    grant = s.admit()
    s.admit("admin", "reviewer")
    s.request("POST", s.team + "/checkout", 403, actor="admin", json={"action": "acquire", "proof": key() + key()}, headers=s.headers)
    body = {"label": "art", "document": s.rev["document"]}
    headers = s.headers
    body["document"]["board"]["color"] = "#AA5500"
    body["proof"] = s.data("POST", s.team + "/preview", actor="normal", headers=headers, json=body)["proof"]
    s.request("POST", s.team + "/commits", 409, actor="normal", json=body, headers=headers)
    token, checkout = s.checkout()
    assert token not in str(s.data("GET", s.team))
    s.request("POST", s.mine + "/commits", 409, headers=headers, json=body)
    s.request("POST", s.team + "/checkout", 409, json={"action": "acquire", "proof": key() + key()}, headers=headers)
    proof = {"X-Studio-Checkout": token}
    s.request("POST", s.team + "/checkout", 409, actor="normal", json={"action": "release", "proof": key() + key(), "checkout_id": checkout})
    s.data("POST", s.team + "/checkout", actor="normal", json={"action": "renew", "proof": token, "checkout_id": checkout})
    editor = {**headers, **proof}
    asset = s.data("POST", s.team + "/uploads", 201, actor="normal", headers=editor, files={"file": ("art.png", picture("green"))})
    assert "original" not in asset["variants"] and asset["id"] in {a["id"] for a in s.data("GET", s.team + "/cut", actor="normal")["assets"]}
    v = s.data("POST", s.team + "/commits", 201, actor="normal", json=body, headers=editor)
    assert v["id"] == s.data("POST", s.team + "/commits", 201, actor="normal", json=body, headers=editor)["id"]
    assert s.data("GET", s.path)["revision"]["document"] == v["document"]
    with Session(s.env["engine"]) as db:
        assert db.get_one(StudioBranch, s.bid).head == 2
        assert db.get_one(StudioRevision, v["id"]).impact["contributor"] == s.ids["normal"]
        assert token not in db.get_one(StudioCheckout, checkout).fingerprint
    s.data("POST", s.team + f"/members/{grant}/revoke")
    s.request("POST", s.team + "/commits", 404, actor="normal", json=body, headers=editor)
    assert s.data("GET", s.team)["checkout"] is None
    s.request("POST", s.mine + "/commits", 412, json=body, headers=headers)
    s.rev = v
    owner, own = s.checkout("owner")
    s.request("POST", s.team + "/checkout", 409, json={"action": "break", "checkout_id": checkout})
    s.data("POST", s.team + "/checkout", json={"action": "break", "checkout_id": own})
    s.request("POST", s.mine + "/commits", 409, json=body, headers={**s.headers, "X-Studio-Checkout": owner})


def test_membership_expires(image_http_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    s = Team(image_http_api, monkeypatch)
    grant = s.admit()
    secret, held = s.checkout()
    with Session(s.env["engine"]) as db:
        db.get_one(StudioCheckout, held).expires_at = datetime.now(UTC)
        db.commit()
    s.request("POST", s.team + "/checkout", 409, actor="normal", json={"action": "renew", "proof": secret, "checkout_id": held})
    assert s.checkout("owner")[1] != held
    with Session(s.env["engine"]) as db:
        membership = db.get_one(StudioMember, grant).membership_id
        db.get_one(UserTenant, membership).status = "0"
        db.commit()
        try:
            s.request("GET", s.team + "/cut", 404, actor="normal")
            db.add(UserTenant(id=key(), user_id=s.ids["normal"], tenant_id=s.ids["owner"], role="normal", invited_by=s.ids["owner"]))
            db.commit()
            s.request("GET", s.team, 404, actor="normal")
            assert not s.data("GET", "/creative/team/inbox", actor="normal")["items"]
        finally:
            row = db.scalar(select(UserTenant).where(UserTenant.tenant_id == s.ids["owner"], UserTenant.user_id == s.ids["normal"], UserTenant.id != membership))
            if row:
                db.delete(row)
                db.flush()
            db.get_one(UserTenant, membership).status = "1"
            db.commit()
