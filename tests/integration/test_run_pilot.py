"""The pilot as the configuration builds it, over HTTP, and the ledger that an operator opens for it."""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa

from api.db.run_models import Run, RunIssuer
from api.run_platform.maintenance import set_gate
from tests.support.agent_turns import agent_dsl
from tests.support.run_bench import Bench, bench, small, working
from tests.support.run_pilot import Page, page

pytestmark = pytest.mark.integration

PLACE = "http://bank.internal:9000/mcp"
ACTION = {"account": "bank-1", "operation": "pay", "lookup": "status", "reference": "number", "key": ["order"], "approval": True}


@pytest.fixture
def b(tmp_path_factory: pytest.TempPathFactory, postgres_service: None) -> Iterator[Bench]:
    with bench(tmp_path_factory.mktemp("pilot")) as value:
        # The ledger of a bench is from yesterday. Opening it again is also what an operator would do.
        value.host(lambda db: set_gate(db, value.generation, "open"))
        yield value


def test_the_configuration_decides_who_may_start(b: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    chosen, other = b.canvas(small()), b.canvas(small())
    kept: dict[str, Any] = {}

    async def begin(person: Page) -> None:
        kept["key"], kept["body"] = await person.reserve(chosen)
        answer = await person.send("POST", "", kept["body"], Idempotency_Key=kept["key"])
        assert answer.status_code == 202, answer.text
        kept["run"] = answer.json()["run"]["id"]
        draft = {name: value for name, value in chosen.items() if name != "revision"} | {"mode": "draft"}
        for target in (other, draft):
            refused = await person.create(target)
            assert refused.status_code == 422, refused.text
            assert refused.json()["error"]["details"] == {"reason": "not_enabled"}

    page(b, monkeypatch, begin, agents=[chosen["id"]])

    async def later(person: Page) -> None:
        # Nothing new starts, and what was accepted can still be asked for and read.
        assert (await person.create(chosen)).json()["error"]["details"] == {"reason": "not_enabled"}
        again = await person.send("POST", "", kept["body"], Idempotency_Key=kept["key"])
        assert again.status_code == 202 and again.json()["run"]["id"] == kept["run"]
        assert (await person.send("GET", "/" + kept["run"])).status_code == 200

    page(b, monkeypatch, later, agents=[])
    with b.engine.connect() as reader:
        assert reader.scalars(sa.select(Run.id)).all() == [kept["run"]]


@pytest.mark.parametrize("why", ["undeclared", "action", "moved", "deleted", "no form"])
def test_a_graph_that_the_configuration_does_not_carry_is_refused(b: Bench, monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    name = "pay" if why == "action" else "look"
    target = b.canvas((agent_dsl if why == "no form" else working)({"bank": (name,)}))
    tool: dict[str, Any] = {"server_id": "bank", "url": PLACE, "tool": name}
    if why == "action":
        # It says that somebody must confirm it, and there is nobody yet who could ask.
        tool["action"] = ACTION
    if why != "deleted":
        b.serve({"bank": "http://elsewhere.internal/mcp" if why == "moved" else PLACE})

    async def begin(person: Page) -> None:
        refused = await person.create(target)
        assert refused.status_code == 422, refused.text
        assert refused.json()["error"]["details"]["reason"] == ("form_required" if why == "no form" else "tool_not_declared")

    page(b, monkeypatch, begin, agents=[target["id"]], tools=[] if why == "undeclared" else [tool])


def test_only_an_operator_opens_a_ledger_and_changes_its_generation(b: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    target = b.canvas(small())

    def gate() -> tuple[str, str]:
        with b.engine.connect() as reader:
            found = reader.execute(sa.select(RunIssuer.generation, RunIssuer.mode)).one()
            return found.generation, found.mode

    async def refused(person: Page) -> None:
        assert (await person.register({"operation": "message", "target": target, "history_revision": 0})).status_code == 503

    async def allowed(person: Page) -> None:
        assert (await person.create(target)).status_code == 202

    with b.engine.begin() as db:
        db.execute(sa.delete(RunIssuer))
    page(b, monkeypatch, refused, agents=[target["id"]])
    b.host(lambda db: set_gate(db, b.generation, "open"))
    page(b, monkeypatch, allowed, agents=[target["id"]])
    b.host(lambda db: set_gate(db, b.generation, "drain"))
    assert gate() == (b.generation, "drain")
    page(b, monkeypatch, refused, agents=[target["id"]])
    # Another generation needs the name of the old one, and nothing may be left there.
    newer = "next-" + uuid4().hex[:8]
    for replace in (None, newer, secrets.token_hex(4)):
        with pytest.raises(ValueError, match=b.generation):
            b.host(lambda db, replace=replace: set_gate(db, newer, "open", replace=replace))
    with pytest.raises(ValueError, match="unfinished"):
        b.host(lambda db: set_gate(db, newer, "open", replace=b.generation))
    with b.engine.connect() as reader:
        (run_id,) = reader.scalars(sa.select(Run.id)).all()
    b.host(lambda db: set_gate(db, b.generation, "open"))
    assert b.cancel(run_id) == "cancelled"
    b.host(lambda db: set_gate(db, newer, "open", replace=b.generation))
    assert gate() == (newer, "open")
    page(b, monkeypatch, refused, agents=[target["id"]])
    b.update(RunIssuer, mode="quarantine")
    with pytest.raises(ValueError, match="put aside"):
        b.host(lambda db: set_gate(db, newer, "open"))
