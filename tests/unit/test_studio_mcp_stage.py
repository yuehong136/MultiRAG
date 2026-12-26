"""Capability-scoped MCP server with the real Skill manifest. No Blender or credentials in CI."""

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastmcp.exceptions import ToolError, ValidationError

from agent.sandbox.production import bridge, broker, policy, runner
from api.skills.package import validate_package
from api.skills.schemas import UploadManifest

Json = dict[str, Any]
SAMPLES = Path(__file__).resolve().parents[2] / "examples/studio"
GUIDES = {k: (SAMPLES / k / "SKILL.md").read_bytes() for k in ("lan-performance", "camera-arc")}
MODEL = b"glTF" + b"demo" * 15


def sample() -> Json:
    return {
        "run": uuid4().hex,
        "purpose": "plan",
        "build": policy.build(),
        "methods": [{"name": name, "version": "1.0.0" if name == "lan-performance" else "1.1.0", "digest": policy.skill_digest(data)} for name, data in GUIDES.items()],
        "asset": policy.sha(MODEL),
        "profile": {"prefix": "Nova", "rig": "nova/2", "probe": "Jacket"},
        "engine": policy.ENGINE,
        "limits": {"turn": [-180, 180], "nod": [-44, 46]},
        "format": "wide",
        "source": {"rig": "nova/2", "frames": 72, "tracks": {}, "set": "terrace", "pins": ["nod"], "prop": "left", "look": {"scarf": True, "armor": True}},
    }


@pytest.fixture
def path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for module in [broker, runner]:
        monkeypatch.setattr(module, "compatible", lambda _p: True)
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / (policy.sha(MODEL) + ".glb")).write_bytes(MODEL)
    return broker.prepare(tmp_path, sample(), GUIDES)


def test_package() -> None:
    pin = UploadManifest(name="lan-performance", version="1.0.0")
    package = validate_package(pin, [("SKILL.md", GUIDES[pin.name])])
    assert package.content_digest == policy.skill_digest(GUIDES[pin.name])
    assert package.content_digest == "8a116a99afb6b550031b3b922ed952dc29db03675591b112d47a07d520f1a2fb"


async def test_scoped_discovery_and_edit(path: Path) -> None:
    scene = runner.Runner(path)
    server = bridge.service(scene)
    assert {x.name for x in await server.list_tools()} == set(broker.INSPECT + broker.PROPOSALS)
    for name in GUIDES:
        assert await server.get_resource(f"skill://{name}/SKILL.md")
    result = await server.call_tool("inspect_scene")
    assert result.structured_content is not None
    assert result.structured_content["result"]["source"] == policy.digest(scene.spec["source"])
    cue = {"control": "turn", "frame": 55, "value": 18, "ease": "smooth"}
    for action in broker.PROPOSALS:
        proof = await server.call_tool(action, {"skill": "camera-arc", "note": "Turn", "cues": [cue]})
        assert proof.structured_content is not None
        data = proof.structured_content["result"]
        assert data["skill"] == "camera-arc"
        assert data["tracks"] == {"turn": [{"frame": 55, "value": 18, "ease": "smooth"}]}
        assert data["steps"] == (list(policy.STEPS) if action == "stage_performance" else [])
        assert data["approval"] == policy.digest({**scene.spec["source"], "tracks": data["tracks"]})
    invalid: list[Json] = [{"control": "nod"}, {"frame": 72}, {"value": -181}, {"control": "x"}, {"value": "2"}, {"script": "shell"}]
    for changes in invalid:
        with pytest.raises((ToolError, ValidationError, ValueError)):
            await server.call_tool("stage_performance", {"skill": "lan-performance", "note": "Test", "cues": [{**cue, **changes}]})
    assert not scene.status()["steps"]


def test_manifest_cannot_be_rebound(path: Path) -> None:
    root = path.parent.parent
    bound = runner.Runner(path)
    assert broker.prepare(root, bound.spec, GUIDES) == path
    variants: list[Json] = [{"run": "../bad"}, {"purpose": "production"}, {"build": "fake"}, {"methods": []}, {"engine": "4"}, {"asset": "any"}]
    for diff in variants:
        with pytest.raises(broker.Unavailable):
            broker.prepare(root, {**bound.spec, **diff}, GUIDES)
    (root / "runs" / ("0" * 32)).symlink_to(path)
    with pytest.raises(broker.Unavailable):
        broker.prepare(root, {**bound.spec, "run": "0" * 32}, GUIDES)
    broker.discard(root, "../bad")
    assert path.is_dir()
    broker.discard(root, path.name)
    assert not path.exists()


async def test_verified_checkpoint(path: Path) -> None:
    spec = sample()
    spec.update(run=path.name, purpose="production")
    (path / "spec.json").write_text(json.dumps(spec))
    bound = runner.Runner(path)
    server = bridge.service(bound)
    assert {x.name for x in await server.list_tools()} == set(broker.INSPECT + policy.STEPS)

    async def no_launch(progress: float, total: float | None, message: str | None) -> None:
        pytest.fail("Unexpected launch")

    with pytest.raises(ValueError, match="prerequisite"):
        await bound.execute("render_frames", no_launch)
    rig = bound.work / "Rig.blend"
    rig.write_bytes(b"known")
    marker = {"scope": bound.scope, "digest": policy.file_digest(rig), "receipt": {"bones": 56}}
    (path / "build_character.ok").write_text(json.dumps(marker))
    assert (await bound.execute("build_character", no_launch)) == {**marker, "replayed": True}
    rig.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="changed"):
        await bound.execute("build_character", no_launch)
    bound.spec_path.write_text("{}")
    with pytest.raises(ValueError, match="authorization"):
        await bound.execute("build_character", no_launch)


def test_each_stage_is_allowlisted(path: Path) -> None:
    with pytest.raises(ValueError):
        runner.isolate(path, path, path, "python")
    with runner.exclusive(path), pytest.raises(BlockingIOError), runner.exclusive(path):
        pytest.fail("concurrent editing")


def test_dressed_figure_is_bound_to_its_run(path: Path) -> None:
    root, model = path.parents[1], b"glTF" + b"worn" * 15
    source = {**sample()["source"], "look": {"scarf": True, "armor": True, "surfaces": [{"part": "Jacket", "image": "a" * 32}]}}
    bare = {**sample(), "purpose": "production", "source": source}
    spec = {**bare, "dressed": policy.sha(model)}
    for request, figure in [(spec, None), (spec, model + b"x"), (bare, model)]:
        with pytest.raises(broker.Unavailable):
            broker.prepare(root, request, GUIDES, figure)
    with pytest.raises(ValueError, match="Missing pictures"):
        runner.Runner(broker.prepare(root, {**bare, "run": uuid4().hex}, GUIDES)).check_inputs()
    file = broker.prepare(root, spec, GUIDES, model)
    assert broker.prepare(root, spec, GUIDES, model) == file
    assert policy.worn(file, spec["dressed"]).read_bytes() == model
    runner.Runner(file).check_inputs()
    (file / "model.glb").write_bytes(model[:-1] + b"y")
    with pytest.raises(broker.Unavailable):
        broker.prepare(root, spec, GUIDES, model)
    with pytest.raises(ValueError, match="Changed figure"):
        runner.Runner(file).check_inputs()


def test_replace_or_forge_rejected(path: Path) -> None:
    bound = runner.Runner(path)
    with pytest.raises(broker.Unavailable):
        broker.prepare(bound.root, bound.spec, {**GUIDES, "camera-arc": GUIDES["lan-performance"]})
    model = policy.asset_file(bound.root, bound.spec["asset"])
    model.write_bytes(MODEL + b"change")
    with pytest.raises(ValueError, match="asset"):
        bound.check_inputs()
    model.write_bytes(MODEL)
    (path / (bound.spec["methods"][1]["digest"] + ".md")).write_bytes(b"changed")
    with pytest.raises(ValueError, match="Skill"):
        bridge.service(bound)
    assert not policy.valid_identity({**bound.spec, "profile": {**bound.spec["profile"], "rig": "lan/1"}})
    with pytest.raises(ValueError):
        policy.asset_file(bound.root, "../asset")


async def test_unknown_method_rejected(path: Path) -> None:
    server = bridge.service(runner.Runner(path))
    with pytest.raises((ToolError, ValidationError, ValueError)):
        await server.call_tool("stage_performance", {"skill": "missing", "note": "Turn", "cues": [{"control": "turn", "frame": 22, "value": 12, "ease": "linear"}]})


async def test_blender_directive_binds_the_window(path: Path) -> None:
    from agent.sandbox.production.edits import compose

    start = sample()
    start.update(run=path.name, window={"start": 4, "end": 12}, rest={"turn": 3})
    (path / "spec.json").write_text(json.dumps(start))
    server = bridge.service(runner.Runner(path))
    cue = {"control": "turn", "frame": 10, "value": 18, "ease": "smooth"}
    args = {"skill": "lan-performance", "note": "Turn locally", "cues": [cue]}
    result = await server.call_tool("stage_performance", args)
    assert result.structured_content is not None
    receipt = result.structured_content["result"]
    expected = compose(start["source"], receipt["tracks"], start["window"])
    assert not expected["tracks"] and expected["pickups"][0]["start"] == 4
    assert [(k["frame"], k["value"]) for k in receipt["tracks"]["turn"]] == [(4, 3), (10, 18), (11, 3)]
    assert receipt["approval"] == policy.digest(expected)
    for frame in [3, 12]:
        with pytest.raises((ToolError, ValidationError, ValueError)):
            await server.call_tool("stage_performance", {**args, "cues": [{**cue, "frame": frame}]})
