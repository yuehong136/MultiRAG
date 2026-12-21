"""Reference cuts, external isolation and release gates over real media and PostgreSQL."""

from datetime import timedelta
from typing import Any

import pytest
import requests
from sqlalchemy.orm import Session

from api.db.db_models import StudioReview, StudioReviewPass
from api.db.services.artwork_store import now
from tests.integration.test_creative_jobs import wait
from tests.support.creative_studio import key
from tests.support.document_image_http import bootstrapped_engine as bootstrapped_engine
from tests.support.document_image_http import image_http_api as image_http_api
from tests.support.document_image_http import image_http_database as image_http_database
from tests.support.document_image_read_service import image_resources as image_resources
from tests.support.studio_team import Team

pytestmark = pytest.mark.integration

Json = dict[str, Any]


def screen(s: Team, *, still: bool = False) -> str:
    if still:
        file = s.data("POST", s.path + "/boards", 201, headers=s.headers, json={"revision_id": s.rev["id"], "name": "Still"})
    else:
        item = s.data("POST", s.path + "/exports", 202, headers=s.headers, json={"revision_id": s.rev["id"], "kind": "review"})
        file = wait(s, s.path + "/jobs/" + item["id"])
        assert file["state"] == "complete"
    r = s.data("POST", s.team + "/reviews", 201, headers=s.headers, json={"revision_id": s.rev["id"], "title": "Screening", "kind": "board" if still else "review", "media_id": file["id"]})
    return s.team + "/reviews/" + r["id"]


def add_cut(s: Team) -> None:
    shot = key()
    s.rev["document"].update(shots=[{"id": shot, "title": "A", "note": "private direction"}], clips=[{"id": key(), "shot_id": shot, "frames": 18}])
    s.rev = s.save(s.path, s.rev)


def link(s: Team, review: str, feedback: bool = True) -> tuple[str, dict[str, str]]:
    secret = key() + key()
    body = {"title": "External", "hours": 24, "feedback": feedback, "secret": secret}
    data = s.data("POST", review + "/passes", 201, json=body, headers=s.headers)
    assert secret not in str(data)
    return s.env["base"] + "/api/v1/creative/screenings/" + data["id"], {"X-Studio-Review": secret}


def test_shared_inbox_pins_issued_media_and_cover_to_a_scoped_review(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Team(image_http_api, monkeypatch)
    grant = s.admit(role="reviewer")

    def inbox() -> Json:
        item: Json = s.data("GET", "/creative/team/inbox", actor="normal")["items"][0]
        return item

    assert inbox()["screening"] is None
    add_cut(s)
    movie = screen(s)
    rev = s.rev["number"]
    s.data("POST", movie + "/notes", 201, headers=s.headers, json={"body": "Confidential", "start": 0, "end": 2, "blocking": True})
    s.rev["document"]["board"]["layers"] = [{"id": key(), "kind": "rect", "color": "#169966"}]
    s.rev = s.save(s.path, s.rev)
    row = inbox()
    assert row["branch"]["head"] == rev + 1 and row["screening"] == {
        "id": movie.split("/")[-1],
        "kind": "review",
        "number": rev,
        "state": "open",
        "frames": 18,
        "title": "Screening",
        "poster": True,
        "open": 1,
    }
    assert all(field not in str(row) for field in ["Confidential", "private direction", "media_id", "sha256"])
    thumb = s.request("GET", movie + "/poster", actor="normal")
    assert thumb.headers["content-type"] == "image/webp" and thumb.content[8:12] == b"WEBP" and len(thumb.content) < 512 * 1024
    s.request("GET", movie + "/poster", 404, actor="other")
    board = screen(s, still=True)
    latest = inbox()["screening"]
    assert latest["kind"] == "board" and latest["poster"] and latest["id"] == board.split("/")[-1] and latest["open"] == 0
    assert s.request("GET", board + "/poster", actor="normal").content[8:12] == b"WEBP"
    assert s.request("GET", movie + "/poster", actor="normal").content == thumb.content
    s.data("POST", s.team + f"/members/{grant}/revoke")
    for path in (board, movie):
        s.request("GET", path + "/poster", 404, actor="normal")


def test_missing_cover_does_not_block_review(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    from pathlib import Path

    from api.db.services import studio_jobs

    def unavailable(_movie: Path) -> Path:
        raise OSError("no poster")

    monkeypatch.setattr(studio_jobs, "movie_poster", unavailable)
    s = Team(image_http_api, monkeypatch)
    s.admit(role="reviewer")
    add_cut(s)
    movie = screen(s)
    row = s.data("GET", "/creative/team/inbox", actor="normal")["items"][0]
    assert row["screening"]["poster"] is False
    s.request("GET", movie + "/poster", 404, actor="normal")
    s.request("GET", movie + "/content", 206, actor="normal", headers={"Range": "bytes=0-1023"})


def test_pass_is_one_preview_and_one_audience(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Team(image_http_api, monkeypatch)
    add_cut(s)
    review = screen(s)
    url, auth = link(s, review)
    link_id = url.split("/")[-1]
    assert requests.get(url, timeout=8).status_code == 422
    assert requests.get(url, headers={"X-Studio-Review": key() + key()}, timeout=8).status_code == 404
    private = {"start": 1, "end": 3, "body": "internal only", "blocking": True}
    note = s.data("POST", review + "/notes", 201, headers=s.headers, json=private)
    page = requests.get(url, headers=auth, timeout=8)
    assert page.status_code == 200 and "no-store" in page.headers["cache-control"]
    assert page.json()["data"]["notes"] == []
    assert all(x not in page.text for x in ["internal only", "private direction", s.pid, s.bid, s.rev["id"], "media_id", s.ids["owner"]])
    assert requests.head(url + "/content", headers=auth, timeout=8).headers["content-type"] == "video/mp4"
    ranged = requests.get(url + "/content", headers={**auth, "Range": "bytes=0-47"}, timeout=8)
    assert ranged.status_code == 206 and ranged.content == s.request("GET", review + "/content").content[:48]

    def post(body: Json, code: int, *, headers: dict[str, str] = auth) -> Json:
        r = requests.post(url + "/notes", headers={**headers, **s.headers}, json=body, timeout=8)
        assert r.status_code == code, (r.status_code, r.text[:130])
        return r.json().get("data", {})

    post(private, 403)
    post({**private, "blocking": False, "thread_id": note["id"]}, 404)
    post({"body": "test", "start": 17, "end": 19}, 422)
    guest = post({"body": "look here", "start": 2, "end": 17, "marks": [{"tool": "arrow", "points": [300, 60, 400, 800]}]}, 201)
    assert guest["author"] == "External"
    text = {"start": 2, "end": 17, "body": "changed", "thread_id": guest["id"]}
    s.request("POST", review + "/notes", 409, headers=s.headers, json=text)
    s.data("POST", review + "/notes", 201, headers=s.headers, json={**text, "to_guest": True})
    result = requests.get(url, headers=auth, timeout=8).json()["data"]
    assert [n["body"] for n in result["notes"]] == ["look here", "changed"]
    assert result["notes"][1]["author"] == ""
    assert "notes" not in requests.get(url + "?known=" + str(result["serial"]), headers=auth, timeout=8).json()["data"]
    other, second = link(s, review, False)
    assert requests.get(other, headers=second, timeout=8).json()["data"]["notes"] == []
    assert requests.post(other + "/notes", headers={**second, **s.headers}, json=text, timeout=8).status_code == 403
    s.data("POST", review + "/passes/" + link_id + "/revoke")
    assert requests.get(url + "/content", headers=auth, timeout=8).status_code == 404
    post(text, 404)
    with Session(s.env["engine"]) as db:
        revoked = db.get(StudioReviewPass, link_id)
        assert revoked is not None and revoked.fingerprint != auth["X-Studio-Review"]
        p = db.get(StudioReviewPass, other.split("/")[-1])
        assert p is not None
        p.created_at = now() - timedelta(days=2)
        p.expires_at = now() - timedelta(days=1)
        db.commit()
    assert requests.get(other, headers=second, timeout=8).status_code == 404


def test_approval_and_changed_branch(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Team(image_http_api, monkeypatch)
    s.admit(role="reviewer")
    s.admit("admin", "approver")
    s.rev["document"]["board"]["layers"] = [{"id": key(), "kind": "rect", "color": "#FF7700"}]
    s.rev = s.save(s.path, s.rev)
    review = screen(s, still=True)
    assert s.request("GET", review + "/publication", 409).json()["detail"] == "review_approval_required"
    assert s.request("GET", review + "/content", actor="admin").content.startswith(b"\x89PNG")
    s.request("GET", review, 404, actor="other")
    s.request("POST", review + "/passes", 403, actor="admin", json={"title": "outside", "hours": 24, "feedback": True, "secret": key() + key()}, headers=s.headers)
    body = {"start": 0, "end": 1, "body": "fix first", "blocking": True, "marks": [{"tool": "box", "points": [0, 0, 3000, 214]}]}
    headers = s.headers
    note = s.data("POST", review + "/notes", 201, actor="normal", headers=headers, json=body)
    assert note == s.data("POST", review + "/notes", 201, actor="normal", headers=headers, json=body)
    s.request("POST", review + "/notes", 409, actor="normal", headers=headers, json={**body, "body": "new"})
    route = review + "/decisions"
    s.request("POST", route, 403, actor="normal", headers=s.headers, json={"action": "approve", "serial": 2})
    s.request("POST", route, 409, actor="admin", headers=s.headers, json={"action": "approve", "serial": 2})
    s.data("POST", route, actor="admin", headers=s.headers, json={"action": "request", "serial": 2, "reason": "amber"})
    s.data("POST", review + "/notes/" + note["id"] + "/resolve", json={"resolved": True, "serial": 3})
    s.request("POST", route, 409, actor="admin", headers=s.headers, json={"action": "approve", "serial": 3})
    approved = s.data("POST", route, actor="admin", headers=s.headers, json={"action": "approve", "serial": 4})
    assert approved["state"] == "approved" and approved["serial"] == 5
    s.request("POST", review + "/notes", 409, json=body, headers=s.headers)
    s.request("GET", review + "/publication", 403, actor="admin")
    plan = s.data("GET", review + "/publication")
    args = {"action": "publish", "proof": plan["proof"], "serial": 5}
    s.request("POST", route, 403, actor="admin", headers=s.headers, json=args)
    s.request("POST", route, 409, headers=s.headers, json={**args, "proof": "a" * 64})
    once = s.headers
    assert s.data("POST", route, headers=once, json=args) == s.data("POST", route, headers=once, json=args)
    s.request("POST", route, 409, headers=s.headers, json={"action": "reopen", "serial": 6})
    old = s.rev["id"]
    s.rev["document"]["board"]["layers"][0]["color"] = "#99FF11"
    s.rev = s.save(s.path, s.rev, "v3")
    latest = screen(s, still=True)
    s.data("POST", latest + "/decisions", headers=s.headers, json={"action": "approve", "serial": 1})
    plan2 = s.data("GET", latest + "/publication")
    assert plan2["previous"]["revision_id"] == old and plan2["delta"]["layers"] == 1
    assert plan2["delta"]["same_media"] is False
    assert s.data("GET", latest + "/compare/" + review.split("/")[-1]) == plan2["delta"]
    s.rev["document"]["board"]["layers"][0]["locked"] = True
    s.rev = s.save(s.path, s.rev, "v4")
    locked = screen(s, still=True)
    same = s.data("GET", locked + "/compare/" + latest.split("/")[-1], actor="normal")
    assert same["same_media"] is True and same["layers"] == 1 and "sha256" not in same
    s.request("GET", locked + "/compare/" + latest.split("/")[-1], 404, actor="other")
    s.request("POST", latest + "/decisions", 409, headers=s.headers, json={"action": "publish", "proof": plan2["proof"], "serial": 2})
    with Session(s.env["engine"]) as db:
        r = db.get(StudioReview, review.split("/")[-1])
        assert r is not None
        assert r.state == "published" and r.decisions[-1]["manifest"] == plan["manifest"]
        assert r.decisions[-1]["manifest"]["revision_id"] == old


def test_merge_keeps_nonintersecting_work(image_http_api: Json, monkeypatch: pytest.MonkeyPatch) -> None:
    s = Team(image_http_api, monkeypatch)
    add_cut(s)
    initial = s.rev["id"]
    branch = s.data("POST", s.path + "/branches", 201, headers=s.headers, json={"revision_id": initial, "title": "Sound"})
    remote = s.data("GET", s.path + "?branch_id=" + branch["id"])["revision"]
    remote["document"]["clips"][0]["frames"] = 24
    remote["document"]["shots"][0]["note"] = "Hold horizon"
    remote["document"]["board"]["color"] = "#AAAAAA"
    peer = s.save(s.path, remote)
    s.rev["document"]["shots"][0]["title"] = "New title"
    s.rev["document"]["board"]["color"] = "#CCCCCC"
    s.rev = s.save(s.path, s.rev)
    target = s.team + "/merge"
    body = {"source_id": peer["id"]}
    preview = s.data("POST", target, json=body, headers=s.headers)
    assert preview["document"] is None and [v["key"] for v in preview["conflicts"]] == ["board/color"]
    assert preview["base"]["id"] == initial
    merged = s.data("POST", target, json={**body, "choices": {"board/color": "current"}}, headers=s.headers)
    assert merged["document"]["shots"][0]["note"] == "Hold horizon"
    assert merged["document"]["shots"][0]["title"] == "New title" and merged["document"]["clips"][0]["frames"] == 24 and merged["document"]["board"]["color"] == "#CCCCCC"
    assert s.data("GET", s.path + "?branch_id=" + s.bid)["revision"]["id"] == s.rev["id"]
    s.save(s.path, peer, "advanced")
    s.request("POST", target, 409, json=body, headers=s.headers)
