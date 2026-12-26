"""Lists, targets, pages and actions over HTTP. Everybody sees only what they started themselves."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.db.db_models import User, UserCanvas, UserCanvasVersion, UserTenant
from api.db.run_models import Run
from api.run_platform.maintenance import set_gate
from tests.support.agent_turns import agent_dsl
from tests.support.run_bench import Bench, bench, small
from tests.support.run_pilot import Page, page

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def shared(tmp_path_factory: pytest.TempPathFactory, postgres_service: None) -> Iterator[Bench]:
    with bench(tmp_path_factory.mktemp("reading")) as value:
        value.host(lambda db: set_gate(db, value.generation, "open"))
        yield value


@pytest.fixture
def member(shared: Bench) -> Iterator[Bench]:
    """Somebody else in the team of the owner."""
    with shared.neighbour() as value:
        with Session(shared.engine) as db, db.begin():
            db.add(UserTenant(id=uuid4().hex, user_id=value.owner, tenant_id=shared.owner, invited_by=shared.owner, role="normal", status="1"))
        yield value


def code(answer: Any) -> tuple[int, str]:
    return answer.status_code, answer.json()["error"]["code"]


def test_everybody_sees_only_their_own_runs(shared: Bench, member: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    target = shared.canvas(small())
    agent = UserCanvas.id == target["id"]
    shared.update(UserCanvas, agent, permission="team")
    mine, theirs = [shared.start(target, f"mine {n}") for n in range(3)], [member.start(target, f"theirs {n}") for n in range(2)]
    elsewhere = shared.start(shared.canvas(small()))
    path = "?agent_id=" + target["id"]

    async def owner(person: Page) -> None:
        found = await person.read(path)
        assert [run["id"] for run in found["runs"]] == mine[::-1] and found["more"] is False
        assert [run["excerpt"] for run in found["runs"]] == ["mine 2", "mine 1", "mine 0"] and found["runs"][0]["revision"] == target["revision"]
        # Owning the Agent does not open what a member did with it.
        for each in ("", "/events", "/actions"):
            assert code(await person.send("GET", f"/{theirs[0]}{each}")) == (404, "RUN_NOT_FOUND")
        # Somebody else's Run is no place to continue from, and neither is one of another Agent.
        for before in (theirs[0], elsewhere, "0" * 32):
            assert code(await person.send("GET", f"{path}&before={before}")) == (400, "RUN_REQUEST_INVALID")

    async def colleague(person: Page) -> None:
        assert [run["id"] for run in (await person.read(path))["runs"]] == theirs[::-1]

    async def refused(person: Page) -> None:
        for each in (path, "/targets/" + target["id"]):
            answer = await person.send("GET", each)
            assert answer.status_code in {401, 404} and target["revision"] not in answer.text

    page(shared, monkeypatch, owner)
    page(member, monkeypatch, colleague)
    with shared.neighbour() as stranger:
        page(stranger, monkeypatch, refused)
    shared.update(UserCanvas, agent, permission="me")
    page(member, monkeypatch, refused)
    shared.update(UserCanvas, agent, permission="team")

    async def disabled(person: Page) -> None:
        shared.update(User, User.id == member.owner, is_active=False)
        await refused(person)

    page(member, monkeypatch, disabled)


def test_new_runs_never_move_a_later_page(shared: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    target = shared.canvas(small())
    runs = [shared.start(target, "x" * 100 + str(n)) for n in range(7)]
    # Many at the same moment, so that only the number of a Run can order them.
    with shared.engine.begin() as db:
        moment = db.scalar(sa.select(Run.created_at).where(Run.id == runs[0]))
        db.execute(sa.update(Run).where(Run.id.in_(runs[1:6])).values(created_at=moment - timedelta(seconds=5)))
    with shared.engine.connect() as reader:
        order = reader.scalars(sa.select(Run.id).where(Run.id.in_(runs)).order_by(Run.created_at.desc(), Run.id.desc())).all()

    async def use(person: Page) -> None:
        seen: list[str] = []
        more = True
        while more:
            found = await person.read(f"?agent_id={target['id']}&limit=2" + (f"&before={seen[-1]}" if seen else ""))
            seen += [run["id"] for run in found["runs"]]
            more = found["more"]
            assert all(len(run["excerpt"]) == 60 for run in found["runs"])
            await person.create(target)
        assert seen == order
        for query in ("", "?agent_id=", f"?agent_id={target['id']}&limit=0", f"?agent_id={target['id']}&limit=101", f"?agent_id={target['id']}&all=1", "?agent_id=a%20b"):
            assert code(await person.send("GET", query)) == (400, "RUN_REQUEST_INVALID"), query

    page(shared, monkeypatch, use, agents=[target["id"]])


def test_a_target_says_what_is_missing(shared: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    good, other, formless, unknown = shared.canvas(small()), shared.canvas(small()), shared.canvas(agent_dsl({})), shared.canvas(small())
    unpublished = shared.canvas(small())
    shared.update(UserCanvasVersion, UserCanvasVersion.id == unpublished["revision"], release=False)
    broken = small()
    name = next(key for key, node in broken["components"].items() if node["obj"]["component_name"] == "Message")
    broken["components"][name]["obj"]["component_name"] = "Email"
    shared.update(UserCanvasVersion, UserCanvasVersion.id == unknown["revision"], dsl=broken)
    newest = uuid4().hex
    with Session(shared.engine) as db, db.begin():
        first = db.get_one(UserCanvasVersion, good["revision"])
        db.add(UserCanvasVersion(id=newest, user_canvas_id=good["id"], dsl=first.dsl, release=True, title="Later", create_time=(first.create_time or 0) + 1))
        db.add(UserCanvasVersion(id=uuid4().hex, user_canvas_id=good["id"], dsl=first.dsl, release=False, title="Draft", create_time=(first.create_time or 0) + 2))

    async def use(person: Page) -> None:
        async def view(target: dict[str, Any]) -> dict[str, Any]:
            found: dict[str, Any] = await person.read("/targets/" + target["id"])
            assert found.pop("agent_id") == target["id"]
            return found

        assert await view(good) == {"available": True, "revision": newest}
        # The page starts exactly what it has shown.
        assert (await person.create(good | {"revision": newest})).status_code == 202
        assert await view(other) == {"available": False, "reason": "not_enabled"}
        assert await view(unpublished) == {"available": False, "reason": "not_published"}
        assert await view(formless) == {"available": False, "revision": formless["revision"], "reason": "form_required"}
        assert await view(unknown) == {"available": False, "revision": unknown["revision"], "reason": "component_not_supported", "component_id": name}
        assert code(await person.send("GET", "/targets/" + "0" * 32)) == (404, "RUN_NOT_FOUND")
        shared.update(UserCanvas, UserCanvas.id == other["id"], canvas_category="dataflow_canvas")
        assert code(await person.send("GET", "/targets/" + other["id"])) == (404, "RUN_NOT_FOUND")

    agents = [target["id"] for target in (good, formless, unknown, unpublished)]
    page(shared, monkeypatch, use, agents=agents)

    async def drained(person: Page) -> None:
        assert (await person.read("/targets/" + good["id"]))["reason"] == "not_accepting"

    shared.host(lambda db: set_gate(db, shared.generation, "drain"))
    try:
        page(shared, monkeypatch, drained, agents=agents)
    finally:
        shared.host(lambda db: set_gate(db, shared.generation, "open"))


def test_events_come_in_pages_with_a_cursor(shared: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    run_id = shared.start(shared.canvas(small()))

    async def use(person: Page) -> None:
        first = await person.read(f"/{run_id}/events?limit=1")
        assert ([event["seq"] for event in first["events"]], first["cursor"], first["last_event_seq"], first["terminal"]) == ([1], 1, 2, False)
        last = await person.read(f"/{run_id}/events?after=2")
        assert (last["events"], last["cursor"], last["last_event_seq"]) == ([], 2, 2)
        assert code(await person.send("GET", f"/{run_id}/events?after=3")) == (400, "CURSOR_CONFLICT")
        for query in ("?after=1.0", "?limit=201", "?limit=0", "?after=", "?seq=1"):
            assert code(await person.send("GET", f"/{run_id}/events{query}")) == (400, "RUN_REQUEST_INVALID"), query
        assert await person.read(f"/{run_id}/actions") == {"actions": []}
        # The other routes still take no question at all.
        assert code(await person.send("GET", f"/{run_id}?after=1")) == (400, "RUN_REQUEST_INVALID")

    page(shared, monkeypatch, use)
    assert shared.cancel(run_id) == "cancelled"

    async def ended(person: Page) -> None:
        found = await person.read(f"/{run_id}/events")
        assert found["terminal"] is True and found["events"][-1]["type"] == "run.cancelled" and found["cursor"] == found["last_event_seq"] == 4

    page(shared, monkeypatch, ended)
