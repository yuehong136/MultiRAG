"""Exercise worker transport and isolation requirements without requiring a Docker daemon."""

import asyncio
import stat
from pathlib import Path

import httpx2
import pytest
from pydantic import ValidationError

from agent.sandbox.studio import worker as runtime
from agent.sandbox.studio.engine import LIMITS, stage_input
from agent.sandbox.studio.journal import Journal, Receipt
from agent.sandbox.studio.protocol import MAX_REQUEST, Launch, Permit, Profile, Provider, ProviderError
from agent.sandbox.studio.server import app_for
from agent.sandbox.studio.worker import Worker
from api.run_platform import RunStatus
from tests.support.studio_render import env, launch


class Engine:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.checking = asyncio.Event()
        self.publish = asyncio.Event()
        self.runs = 0
        self.cleanups = 0
        self.broken = False
        self.stuck = False

    async def render(self, launch: Launch) -> bytes:
        self.runs += 1
        self.started.set()
        await self.release.wait()
        return b"private candidate"

    async def verify(self, profile: Profile, candidate: bytes) -> bytes:
        self.checking.set()
        assert profile == "python" and candidate == b"private candidate"
        await self.publish.wait()
        if self.broken:
            raise ValueError("private failure")
        return b"verified media"

    async def reap(self) -> None:
        self.cleanups += 1
        if self.stuck:
            raise OSError("cleanup failed")


def fixture(root: Path) -> tuple[Worker, Engine, Launch]:
    db = Journal(root)
    engine = Engine()
    event = launch(db)
    provider = Provider(environment=env(db), allowed=[Permit(profile="python", digest=event.approval.case.pin.digest)])
    return Worker(provider, db, engine), engine, event


def test_no_credentials_identifiers_commands_or_writeable_input(tmp_path: Path) -> None:
    _, _, event = fixture(tmp_path)
    path = stage_input(tmp_path, event)
    assert sorted(str(f.relative_to(path)) for f in path.rglob("*") if f.is_file()) == ["package/SKILL.md", "package/scripts/run.py", "spec.json"]
    for f in path.rglob("*"):
        if f.is_file():
            assert not f.is_symlink() and stat.S_IMODE(f.stat().st_mode) == 0o444
    spec = (path / "spec.json").read_text()
    assert spec == event.spec.model_dump_json() and "id" not in [*event.spec.model_dump()]
    assert event.approval.scope not in spec and event.approval.case.pin.skill_id not in spec
    args = " ".join(LIMITS)
    for flag in (
        "--network none",
        "--pull=never",
        "--cap-drop=ALL",
        "--read-only",
        "--user 65532:65532",
        "--security-opt=no-new-privileges",
        "--memory=1536m",
        "--cpus=2",
        "--pids-limit=128",
        "--log-driver=none",
    ):
        assert flag in args
    event.files["../escape"] = "not allowed"
    with pytest.raises(ValidationError):
        stage_input(tmp_path, event)


async def test_private_transport_checks_proofs_and_only_returns_verified_bytes(tmp_path: Path) -> None:
    runner, engine, event = fixture(tmp_path)
    auth = event.approval
    url = f"/runs/{auth.scope}/{auth.run_id}"
    transport = httpx2.ASGITransport(app=app_for(runner))
    async with httpx2.AsyncClient(transport=transport, base_url="http://local", trust_env=False) as client:
        assert (await client.get("/profile")).json() == runner.provider.model_dump()
        assert (await client.post("/launch", content=b"0" * (MAX_REQUEST + 1))).status_code == 413
        assert (await client.post("/launch", content=b'{"secret":"untrusted"}')).status_code == 422
        assert (await client.get("/runs/invalid")).status_code == 404
        replies = await asyncio.gather(*(client.post("/launch", content=event.model_dump_json()) for _ in range(5)))
        assert {r.status_code for r in replies} == {200}
        assert len({r.json()["events"][0]["event_id"] for r in replies}) == 1
        await asyncio.wait_for(engine.started.wait(), 2)
        assert (await client.get(url.replace(auth.scope, "6" * 64))).status_code == 404
        assert (await client.get(url + "/media")).status_code == 409
        engine.release.set()
        await asyncio.wait_for(engine.checking.wait(), 2)
        assert (await client.get(url + "/media")).status_code == 409
        engine.publish.set()
        assert runner.task
        await runner.task
        row = await client.get(url)
        assert Receipt.model_validate_json(row.content).projection().lifecycle.status == RunStatus.COMPLETED
        assert "scripts/run.py" not in row.text and "pivot" not in row.text
        assert (await client.get(url + "/media")).content == b"verified media"
        assert (await client.get(f"/runs/{auth.scope}")).json() == [row.json()]
        assert (await client.post(url + "/cancel")).json() == row.json()
        assert (await client.post("/launch", content=event.model_dump_json())).json() == row.json()
        assert engine.runs == 1
        runner.provider.allowed.clear()
        assert (await client.get(url + "/media")).status_code == 404
        assert (await client.post("/launch", content=event.model_dump_json())).status_code == 403
        assert (await client.get(f"/runs/{auth.scope}")).json() == []


@pytest.mark.parametrize("phase", ["render", "checking", "shutdown", "stuck", "timeout", "broken"])
async def test_cancellation_or_a_bad_output_never_publishes(tmp_path: Path, phase: str, monkeypatch: pytest.MonkeyPatch) -> None:
    runner, engine, event = fixture(tmp_path)
    auth = event.approval
    if phase == "timeout":
        monkeypatch.setattr(runtime, "TIME_LIMIT", 0.1)
    await runner.submit(event)
    await asyncio.wait_for(engine.started.wait(), 2)
    if phase in ("checking", "broken"):
        engine.release.set()
        await asyncio.wait_for(engine.checking.wait(), 2)
    if phase == "broken":
        engine.broken = True
        engine.publish.set()
    elif phase == "shutdown":
        await runner.stop()
    elif phase != "timeout":
        engine.stuck = phase == "stuck"
        await runner.cancel(auth.scope, auth.run_id)
    assert runner.task
    await asyncio.wait_for(runner.task, 2)
    receipt = runner.journal.get(auth.scope, auth.run_id)
    assert engine.runs == 1 and engine.cleanups == 1
    assert receipt.artifact is None and "private" not in receipt.model_dump_json()
    if phase in ("timeout", "broken"):
        assert receipt.failure == ("timeout" if phase == "timeout" else "invalid_output")
    elif phase == "stuck":
        assert receipt.failure == "interrupted" and not runner.ready
        with pytest.raises(ProviderError):
            await runner.submit(event)
    else:
        assert receipt.projection().lifecycle.status == RunStatus.CANCELLED


async def test_disconnect_while_committing_claim_does_not_drop_or_repeat_the_job(tmp_path: Path) -> None:
    runner, engine, event = fixture(tmp_path)
    async with runner.lock:
        outer = asyncio.create_task(runner.durable(runner.submit(event)))
        await asyncio.sleep(0)
        assert len(runner.pending) == 1
        outer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer
    await asyncio.wait_for(engine.started.wait(), 2)
    replay = await runner.submit(event)
    assert replay.projection().lifecycle.status == RunStatus.RUNNING
    engine.release.set()
    engine.publish.set()
    assert runner.task
    await runner.task
    replay = await runner.submit(event)
    assert replay.projection().lifecycle.status == RunStatus.COMPLETED and engine.runs == 1
