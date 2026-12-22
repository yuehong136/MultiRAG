"""No Docker, object store or mocked media approval is needed for the claim protocol."""

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from agent.sandbox.studio.journal import Journal, Receipt
from agent.sandbox.studio.protocol import (
    RETENTION,
    Approval,
    Artifact,
    Case,
    Environment,
    Launch,
    ProviderError,
    Spec,
    Toolchain,
    package_digest,
)
from api.run_platform import RunStatus
from api.skills.usage import Pin, checksum


def env(store: Journal) -> Environment:
    tools = Toolchain(python="3.11", pillow="9", node="v24", remotion="4", react="19", three="0.188", chromium="156", ffmpeg="5", lock="a" * 64)
    return Environment(registry=store.identity, image="sha256:" + "f" * 64, tools=tools)


def launch(store: Journal, rid: str = "1" * 32) -> Launch:
    layer = {"x": 10, "y": 20, "width": 500, "height": 500, "pivot": {"x": 120, "y": 400, "angle": 10}}
    spec = Spec.model_validate({"format": "wide", "layers": [layer], "focus": 0, "palette": "brass"})
    base = Path(__file__).resolve().parents[2] / "agent/sandbox/studio/examples/lan-registration"
    files = {name: (base / name).read_text() for name in ["SKILL.md", "scripts/run.py"]}
    pin = Pin(provider="assets", space_id="a" * 32, skill_id="b" * 32, version_id="c" * 32, version="1.0.0", digest=package_digest("python", files))
    case = Case(profile="python", pin=pin, revision_id="d" * 32, layer_id="e" * 32, environment=env(store).fingerprint(), palette=spec.palette, input_digest=checksum(spec.model_dump()))
    auth = Approval(case=case, scope="3" * 64, run_id=rid, expires=int(time.time()) + 120)
    return Launch(approval=auth, confirmation=auth.proof(), spec=spec, files=files)


def test_claims_are_durable_serialized_and_bind_context(tmp_path: Path) -> None:
    log = Journal(tmp_path)
    request = launch(log)
    auth = request.approval
    with ThreadPoolExecutor(max_workers=6) as pool:
        replies = list(pool.map(lambda _: log.claim(auth, env(log)), range(12)))
    assert sum(fresh for _, fresh in replies) == 1
    assert all(item == replies[0][0] for item, _ in replies)
    current = replies[0][0]
    assert current.projection().lifecycle.status == RunStatus.QUEUED
    assert log.recent(auth.scope) == [current]
    assert log.recent("4" * 64) == []
    with pytest.raises(ProviderError) as collision:
        log.claim(auth.model_copy(update={"expires": auth.expires - 10}), env(log))
    assert collision.value.status == 409
    with pytest.raises(ProviderError) as busy:
        log.claim(launch(log, "2" * 32).approval, env(log))
    assert busy.value.status == 429
    before_restart = Journal(tmp_path)
    replay, fresh = before_restart.claim(auth, env(before_restart))
    assert not fresh and replay.projection().lifecycle.status == RunStatus.CANCELLED


def test_crash_after_dispatch_never_restarts_or_publishes_stale_results(tmp_path: Path) -> None:
    log = Journal(tmp_path)
    auth = launch(log).approval
    queued, _ = log.claim(auth, env(log))
    run = queued.next("run.started")
    log.save(run)
    with pytest.raises(ValueError, match="Missing artifact"):
        run.next("run.completed", artifact=Artifact.of(b"unchecked"))
    restarted = Journal(tmp_path)
    replay, fresh = restarted.claim(auth, env(restarted))
    assert not fresh and replay.projection().lifecycle.status == RunStatus.INTERRUPTED
    assert replay.failure == "interrupted"
    with pytest.raises(ProviderError):
        log.save(run.next("artifact.checking"))
    assert restarted.get(auth.scope, auth.run_id) == replay


def test_artifacts_are_bound_to_approval_and_expire_without_rearming(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = Journal(tmp_path)
    auth = launch(log).approval
    job = log.claim(auth, env(log))[0]
    for step in ("run.started", "artifact.checking"):
        job = job.next(step)
        log.save(job)
    done = job.next("run.completed", artifact=Artifact.of(b"verified"))
    with pytest.raises(ProviderError):
        log.save(done, b"other")
    assert log.get(auth.scope, auth.run_id) == job
    log.save(done, b"verified")
    assert log.content(log.get(auth.scope, auth.run_id)) == b"verified"
    assert b"scripts/run.py" not in log.path.read_bytes() and b"pivot" not in log.path.read_bytes()
    with pytest.raises(ProviderError) as denied:
        log.get("4" * 64, auth.run_id)
    assert denied.value.status == 404
    with pytest.raises(ValueError):
        Receipt.model_validate_json(done.model_dump_json().replace(auth.scope, "4" * 64, 1))
    clock = int(time.time()) + RETENTION + 1
    monkeypatch.setattr(time, "time", lambda: clock)
    log.expire()
    assert log.recent(auth.scope) == []
    with pytest.raises(ProviderError) as gone:
        log.claim(auth.model_copy(update={"expires": clock + 90}), env(log))
    assert gone.value.status == 410
    assert b"verified" not in log.path.read_bytes()


@pytest.mark.parametrize("key", ["case", "focus", "tile", "extra", "script", "path", "network", "implicit", "profile", "unknown"])
def test_only_approved_pose_and_exact_files_can_reach_a_container(tmp_path: Path, key: str) -> None:
    event = launch(Journal(tmp_path))
    data: dict[str, Any] = event.model_dump()
    match key:
        case "case":
            data["approval"]["case"]["revision_id"] = "f" * 32
        case "focus":
            data["spec"]["focus"] = 2
        case "tile":
            data["spec"]["layers"][0]["x"] = 47
        case "extra":
            data["files"][".env"] = "x"
        case "script":
            data["files"]["scripts/run.py"] += " "
        case "path":
            data["files"]["../run.py"] = data["files"].pop("scripts/run.py")
        case "network":
            data["spec"]["url"] = "https://invalid.invalid/"
        case "implicit":
            data["confirmation"] = True
        case "profile":
            data["approval"]["case"]["profile"] = "remotion"
        case _:
            data["spec"]["layers"][0]["asset_id"] = "f" * 32
    with pytest.raises(ValidationError):
        Launch.model_validate(data)


def test_approval_expires_and_cannot_move_to_a_new_environment(tmp_path: Path) -> None:
    log = Journal(tmp_path)
    auth = launch(log).approval
    other = env(log).model_copy(update={"image": "sha256:" + "0" * 64})
    with pytest.raises(ProviderError):
        log.claim(auth, other)
    for expiry in (int(time.time()) - 1, int(time.time()) + 600):
        with pytest.raises(ProviderError):
            log.claim(auth.model_copy(update={"expires": expiry}), env(log))
    assert log.recent(auth.scope) == []
