"""Continue Runs in other processes, over real HTTP answers and independently read PostgreSQL rows."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from agent.progress import ENGINE, ProgressError, ProgressUnreadable
from api.db.db_models import User, UserCanvasVersion
from api.db.run_models import Run, RunInteraction, RunIssuer, RunNodeResult, RunProgress
from api.db.services.canvas_run_access import background_access
from api.run_platform import maintenance
from api.run_platform.commands import Refused
from api.run_platform.execution import Execution
from api.run_platform.lease import Held
from api.run_platform.progress import PostgresJournal
from api.run_platform.tools import NO_TOOLS
from tests.support.run_admission import GENER, SECRET_TEXT, Lab, answer_binding, cancel_binding, check
from tests.support.run_admission import lab as lab
from tests.support.run_admission import pair_lab as pair_lab
from tests.support.run_progress_host import AGAIN, BAD, COUNT, GOOD, LEFT, RIGHT, Job, calls, execute, expire, flow, hosted, recorded, refused, rows, saved, spawned, take, until

pytestmark = pytest.mark.integration

FIRST = {LEFT: {"name": "synthetic-left"}, RIGHT: {"name": "synthetic-right"}}


class Subject:
    """One Run of the flow, executed in this process unless a test spawns another."""

    def __init__(self, lab: Lab, folder: Path) -> None:
        self.lab = lab
        lab.canvas(flow())
        self.run = lab.create()
        self.id = str(self.run["id"])
        self.log = folder / (uuid4().hex + ".calls")

    def job(self, held: Held | None = None, hang: str = "") -> Job:
        version = None if held else self.lab.a.read(self.id).json()["run"]["version"]
        return Job(self.lab.engine.url.render_as_string(hide_password=False), self.lab.owner, self.id, self.log, version, held, hang)

    def behind(self, hang: str = "") -> Job:
        """The next host after the current one has gone silent."""
        expire(self.lab.engine, self.id)
        return Job(self.lab.engine.url.render_as_string(hide_password=False), self.lab.owner, self.id, self.log, hang=hang, behind=self.fence)

    def go(self, held: Held | None = None) -> tuple[str, list[tuple[int, dict[str, Any]]]]:
        job = self.job(held)
        with recorded(job):
            return hosted(job.url, lambda sessions: execute(sessions, job))

    def answer(self, response: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """Reserve on one replica and submit on the other."""
        wait = check(self.lab.a.read(self.id), 200)["run"]
        assert wait["status"] == "waiting_input" and wait["interaction"]["forms"].keys() == response.keys()
        binding, body = answer_binding(wait)
        key = self.lab.a.reserve(binding)
        return dict(check(self.lab.b.send(key, body=body | {"response": response}, run_id=self.id), 202)["run"])

    def write(self, held: Held, call: Callable[[PostgresJournal], Any]) -> None:
        hosted(self.job(held).url, lambda sessions: call(PostgresJournal(Execution(sessions, background_access({"source": "web_session", "user_id": self.lab.owner}), GENER, held, NO_TOOLS), flow())))

    @property
    def rows(self) -> dict[str, list[Any]]:
        return rows(self.lab.engine, self.id)

    @property
    def fence(self) -> int:
        with Session(self.lab.engine) as reader:
            return reader.get_one(Run, self.id).fence


@pytest.fixture
def subject(lab: Lab, tmp_path: Path) -> Subject:
    return Subject(lab, tmp_path)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def test_every_stretch_moves_to_another_process_and_nothing_runs_twice(subject: Subject) -> None:
    lab = subject.lab
    assert subject.go()[0] == "waiting_input"
    assert saved(lab.engine, subject.id) == (2, set())
    subject.answer(FIRST)
    # Kill the process while one node of the batch has finished and its sibling has not.
    with spawned(subject.job(hang=BAD)) as second:
        until(lab.engine, subject.id, GOOD)
        second.kill()
    assert saved(lab.engine, subject.id) == (3, {GOOD})
    lab.proof(subject.id)
    with spawned(subject.behind()) as third:
        assert third.held.fence == second.held.fence + 2 and third.finish()[0] == "waiting_input"
    subject.answer({AGAIN: {"name": "round one"}})
    assert subject.go()[0] == "waiting_input"
    subject.answer({AGAIN: {"name": "round two"}})
    with spawned(subject.job()) as fifth:
        outcome, events = fifth.finish()
    assert outcome == "finished"
    text = "".join(event["data"]["content"] for _, event in events if event["event"] == "message")
    assert text == "synthetic-left/synthetic-right/round two/112/[1e+22, 1e+22]"
    count = calls(subject.log)
    assert count == {"begin": 1, LEFT: 1, RIGHT: 1, GOOD: 1, BAD: 2, "Loop:repeat": 1, "LoopItem:step": 3, AGAIN: 2, COUNT: 2, "Message:answer": 1}
    proof = lab.proof(subject.id)
    # The graph is through and saved. Ending the Run is a transaction of its own.
    assert proof["status"] == "running" and proof["terminal"] is None and proof["fence"] == fifth.held.fence
    assert [wait[1] for wait in proof["waits"]] == ["submitted"] * 3 and all(wait[3] for wait in proof["waits"])
    with Session(lab.engine) as reader:
        waits = list(reader.scalars(sa.select(RunInteraction).where(RunInteraction.run_id == subject.id).order_by(RunInteraction.occurrence)))
        assert [wait.response for wait in waits] == [FIRST, {AGAIN: {"name": "round one"}}, {AGAIN: {"name": "round two"}}]
        assert [wait.checkpoint["applied_submission"] for wait in waits] == [None, waits[0].submission_id, waits[1].submission_id]
        assert reader.get_one(RunProgress, subject.id).submission_id == waits[2].submission_id
    # Reading the finished progress again invokes nothing and saves nothing.
    before = subject.rows
    outcome, events = subject.go(fifth.held)
    assert outcome == "finished" and [event["event"] for _, event in events] == ["workflow_finished"]
    assert subject.rows == before and calls(subject.log) == count


@pytest.mark.parametrize(
    ("table", "condition", "left"),
    [
        ("t_ai_run_node_results", "TRUE", (1, set())),
        ("t_ai_run_progress", "NEW.step = 2", (1, {"begin"})),
        ("t_ai_run_interactions", "TRUE", (1, {"begin"})),
        ("t_ai_run_events", "NEW.kind = 'interaction.required'", (1, {"begin"})),
        ("t_ai_run_outbox", "TRUE", (1, {"begin"})),
        ("t_ai_runs", "NEW.status = 'waiting_input'", (1, {"begin"})),
    ],
)
def test_a_failed_write_leaves_the_previous_step_whole(subject: Subject, table: str, condition: str, left: tuple[int, set[str]]) -> None:
    # Take the Run first, so that only the later writes can fail.
    held = hosted(subject.job().url, lambda sessions: take(sessions, subject.job()))
    with refused(subject.lab.engine, table, condition):
        with pytest.raises(ProgressError, match="was not saved"):
            subject.go(held)
        assert saved(subject.lab.engine, subject.id) == left
        before = subject.rows
        assert before["t_ai_run_interactions"] == [] and subject.fence == held.fence
        with pytest.raises(ProgressError, match="was not saved"):
            subject.go(held)
        assert subject.rows == before
    assert subject.go(held)[0] == "waiting_input"
    assert saved(subject.lab.engine, subject.id) == (2, set())
    assert calls(subject.log)["begin"] == (1 if left[1] else 3)
    assert subject.lab.proof(subject.id)["status"] == "waiting_input"


def test_a_failed_start_leaves_the_run_queued(subject: Subject) -> None:
    before = subject.rows
    for table in ("t_ai_run_progress", "t_ai_run_events", "t_ai_run_outbox"):
        with refused(subject.lab.engine, table), pytest.raises(sa.exc.DBAPIError, match="controlled rollback"):
            subject.go()
        assert subject.rows == before
    assert not calls(subject.log)


def test_a_late_writer_changes_nothing(subject: Subject) -> None:
    lab = subject.lab
    assert subject.go()[0] == "waiting_input"
    late = Held(subject.id, subject.fence - 1)

    def rejected(held: Held, step: int) -> None:
        before = subject.rows
        for call in (
            lambda journal: journal.boundary(step + 1, "{}"),
            lambda journal: journal.pause(step + 1, "{}", (AGAIN,)),
            lambda journal: journal.result(step, GOOD, "{}"),
        ):
            with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
                subject.write(held, call)
        with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
            subject.go(held)
        assert subject.rows == before

    rejected(late, 2)
    subject.answer(FIRST)
    rejected(late, 2)
    # The next executor holds the same step, but under another fence.
    with spawned(subject.job(hang=BAD)) as stretch:
        until(lab.engine, subject.id, GOOD)
        rejected(late, 3)
        stretch.kill()
    before = subject.rows
    for call in (lambda journal: journal.result(2, BAD, "{}"), lambda journal: journal.boundary(3, "{}"), lambda journal: journal.boundary(5, "{}")):
        with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
            subject.write(stretch.held, call)
    with pytest.raises(sa.exc.IntegrityError):
        subject.write(stretch.held, lambda journal: journal.result(3, GOOD, "{}"))
    assert subject.rows == before
    assert subject.go(stretch.held)[0] == "waiting_input"
    # A cancelled wait ends the Run. Nobody can begin it again.
    check(lab.b.send(lab.a.reserve(cancel_binding(subject.id)), run_id=subject.id), 200)
    rejected(stretch.held, 5)
    with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
        subject.go()


def test_start_needs_the_exact_queued_version_and_an_open_gate(subject: Subject) -> None:
    lab = subject.lab
    job = subject.job()
    for version in (0, (job.version or 0) + 1):
        stale = Job(job.url, job.owner, job.run_id, job.calls, version)
        with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
            hosted(job.url, lambda sessions, stale=stale: execute(sessions, stale))
    with lab.engine.begin() as db:
        db.execute(sa.update(RunIssuer).values(mode="drain"))
    try:
        with pytest.raises(Refused, match="RUN_CONTROL_PLANE_UNAVAILABLE"):
            subject.go()
    finally:
        with lab.engine.begin() as db:
            db.execute(sa.update(RunIssuer).values(mode="open"))
    assert subject.go()[0] == "waiting_input"
    with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
        subject.go()
    pending = subject.answer(FIRST)
    # The form pilot of H0-05.1 has no saved step, and neither path takes over the other.
    with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
        lab.wait(pending, lab.proof(subject.id)["waits"][0][2])
    lab.canvas()
    pilot = lab.wait(lab.create())
    key, body = answer_binding(pilot)
    check(lab.b.send(lab.a.reserve(key), body=body, run_id=pilot["id"]), 202)
    subject.id = pilot["id"]
    before = subject.rows
    with pytest.raises(Refused, match="RUN_STATE_CONFLICT"):
        subject.go()
    assert subject.rows == before


@pytest.fixture
def halfway(subject: Subject) -> tuple[Subject, Held]:
    """An answered step whose batch was interrupted after one node."""
    assert subject.go()[0] == "waiting_input"
    subject.answer(FIRST)
    held: list[Held] = []
    job = subject.job()
    with refused(subject.lab.engine, "t_ai_run_node_results", f"NEW.node_id = '{BAD}'"), recorded(job), pytest.raises(ProgressError):
        hosted(job.url, lambda sessions: execute(sessions, job, held.append))
    assert saved(subject.lab.engine, subject.id) == (3, {GOOD})
    return subject, held[0]


def _progress(change: Callable[[dict[str, Any]], None]) -> Callable[[Session, Subject], None]:
    def apply(db: Session, subject: Subject) -> None:
        row = db.get_one(RunProgress, subject.id)
        content = json.loads(row.document or "")
        change(content)
        row.document = json.dumps(content)
        row.digest = _digest(row.document)

    return apply


def _bytes(db: Session, subject: Subject) -> None:
    row = db.get_one(RunProgress, subject.id)
    row.document = (row.document or "") + " "


def _node_bytes(db: Session, subject: Subject) -> None:
    db.execute(sa.update(RunNodeResult).where(RunNodeResult.run_id == subject.id).values(document="{}"))


def _node_content(db: Session, subject: Subject) -> None:
    db.execute(sa.update(RunNodeResult).where(RunNodeResult.run_id == subject.id).values(document="{}", digest=_digest("{}")))


def _missing(db: Session, subject: Subject) -> None:
    db.execute(sa.delete(RunNodeResult).where(RunNodeResult.run_id == subject.id))
    db.execute(sa.delete(RunProgress).where(RunProgress.run_id == subject.id))


def _other_answer(db: Session, subject: Subject) -> None:
    db.get_one(RunProgress, subject.id).submission_id = "another"


def _payload(db: Session, subject: Subject) -> None:
    db.get_one(Run, subject.id).payload = None


def _republished(db: Session, subject: Subject) -> None:
    version = db.get_one(UserCanvasVersion, subject.lab.version)
    version.dsl["components"][BAD]["obj"]["params"]["variables"][0]["parameter"] = 2
    flag_modified(version, "dsl")


def _withdrawn(db: Session, subject: Subject) -> None:
    db.get_one(UserCanvasVersion, subject.lab.version).release = False


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (_bytes, "missing or damaged"),
        (_node_bytes, "damaged"),
        (_node_content, "cannot be read"),
        (_missing, "missing or damaged"),
        (_other_answer, "used another answer"),
        (_payload, "does not belong"),
        (_progress(lambda content: content.update(v=ENGINE + 1)), "cannot be read"),
        (_progress(lambda content: content.update(graph="b" * 64)), "cannot be read"),
        (_progress(lambda content: content["nodes"].pop(BAD)), "cannot be read"),
        (_republished, "TARGET_REVISION_CONFLICT"),
        (_withdrawn, "RUN_NOT_FOUND"),
    ],
    ids=["text", "node-text", "node-content", "missing", "other-answer", "erased-input", "newer-version", "other-graph", "missing-node", "changed-graph", "withdrawn-graph"],
)
def test_unreadable_or_foreign_progress_stops_before_any_node(halfway: tuple[Subject, Held], damage: Callable[[Session, Subject], None], message: str) -> None:
    subject, held = halfway
    with Session(subject.lab.engine) as db, db.begin():
        damage(db, subject)
    before, count = subject.rows, calls(subject.log)
    for _ in range(2):
        with pytest.raises((Refused, ProgressUnreadable), match=message):
            subject.go(held)
    assert subject.rows == before
    assert calls(subject.log) == count


def test_access_withdrawn_after_sign_in_stops_the_next_load(halfway: tuple[Subject, Held]) -> None:
    subject, held = halfway
    job = subject.job(held)

    def active(value: bool) -> None:
        with subject.lab.engine.begin() as db:
            db.execute(sa.update(User).where(User.id == subject.lab.owner).values(is_active=value))

    before, count = subject.rows, calls(subject.log)
    try:
        # The access already exists. Only the fresh check inside ``load`` can notice.
        with recorded(job), pytest.raises(Refused, match="RUN_NOT_FOUND"):
            hosted(job.url, lambda sessions: execute(sessions, job, lambda _: active(False)))
    finally:
        active(True)
    assert subject.rows == before and calls(subject.log) == count
    assert subject.go(held)[0] == "waiting_input"
    assert calls(subject.log) - count == {BAD: 1, "Loop:repeat": 1, "LoopItem:step": 1}


def test_erasure_forgets_the_progress(halfway: tuple[Subject, Held]) -> None:
    subject, held = halfway
    lab = subject.lab
    with lab.engine.connect() as reader:
        private = reader.execute(sa.text("SELECT string_agg(document, '') FROM usr_ai.t_ai_run_progress WHERE run_id = :id"), {"id": subject.id}).scalar_one()
    assert SECRET_TEXT in private and "synthetic-left" in private
    assert subject.go(held)[0] == "waiting_input"
    check(lab.b.send(lab.a.reserve(cancel_binding(subject.id)), run_id=subject.id), 200)
    with lab.engine.begin() as db:
        db.execute(sa.update(RunIssuer).values(mode="drain"))
    try:
        lab.host(lambda db: maintenance.erase_closed_scope(db, GENER, subject.run["thread_id"]))
    finally:
        with lab.engine.begin() as db:
            db.execute(sa.update(RunIssuer).values(mode="open"))
    assert saved(lab.engine, subject.id) == (None, set())
    everything = json.dumps(subject.rows, default=str)
    assert SECRET_TEXT not in everything and "synthetic-left" not in everything
