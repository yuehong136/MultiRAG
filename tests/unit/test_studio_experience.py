import json
from hashlib import sha256
from io import BytesIO
from zipfile import ZipFile

import pytest

from api.media.studio_experience import FRAME_MAP, REFERENCE, Language, portable, recorded
from api.media.studio_protocol import StudioError
from api.media.studio_recipe import BUILTINS, Camera, Controls, Invocation, Package, Rehearse, Titles
from api.media.studio_skill_compile import compile_trial, project
from api.skills.import_review import inspect
from api.skills.import_sources import ImportSpec, snapshot
from api.skills.usage import checked_context, permits_implicit


def move(edge: str, frames: int = 6) -> Camera:
    first = {"x": 360, "y": 173, "zoom": 104}
    last = {"x": 455, "y": 530, "zoom": 149}
    return Camera.model_validate(
        {
            "tool": "camera/1",
            "hold": {"edge": edge, "frames": frames},
            "points": [
                {**first, "at": 0},
                {**first, "at": 1150},
                {"x": 370, "y": 364, "zoom": 125, "at": 5000},
                {**last, "at": 8850},
                {**last, "at": 10000},
            ],
        }
    )


@pytest.mark.parametrize("edge", ["start", "end"])
@pytest.mark.parametrize("reverse", [False, True])
def test_captured_timing_recreates_the_approved_integer_frames(edge: str, reverse: bool) -> None:
    source = move(edge)
    actual = ("end" if edge == "start" else "start") if reverse else edge
    controls = Controls(mirror=True, strength=80, reverse=reverse)
    for size in range(15, 289):
        trial = Rehearse(revision_id="a" * 32, target_id="b" * 32, frame=7, start=5, end=5 + size, language="en", skill=Invocation(source="c" * 32, controls=controls))
        spec = compile_trial(source, trial)
        derived = recorded(spec, source)
        assert derived.hold and derived.hold.edge == actual and derived.hold.frames == 6
        assert project(derived, Controls(), 5, 5 + size) == spec.keys
        first, second, _, penultimate, last = project(derived, Controls(), 0, 72)
        assert (second.at - first.at if actual == "start" else last.at - penultimate.at) == 5
        manual = spec.model_copy(update={"skill": None})
        normalized = recorded(manual, None)
        assert not normalized.hold and project(normalized, Controls(), 5, 5 + size) == spec.keys


def test_reverse_rounding_and_missing_provenance() -> None:
    original = Camera.model_validate({"tool": "camera/1", "points": [{"at": i, "x": 300, "y": 500, "zoom": z} for i, z in [(0, 105), (5000, 120), (10000, 125)]]})
    invocation = Rehearse(revision_id="b" * 32, target_id="c" * 32, start=7, end=79, frame=17, language="en", skill=Invocation(source="a" * 32, controls=Controls(reverse=True)))
    spec = compile_trial(original, invocation)
    assert spec.keys[1].at == 42
    assert project(recorded(spec, original), Controls(), 7, 79) == spec.keys
    with pytest.raises(StudioError, match="skill_capture_unavailable"):
        recorded(spec, None)
    with pytest.raises(StudioError, match="skill_changed"):
        recorded(spec, move("start"))


@pytest.mark.parametrize("language", ["zh", "en", "ko"])
@pytest.mark.parametrize("recipe", [move("end"), Titles(tool="title/1", patterns=["[{text}]", "«{text}»"])])
def test_export_is_reproducible_manual_guidance_and_typed_data(language: Language, recipe: Camera | Titles) -> None:
    private = "c" * 32
    package = Package(schema_version="cairvo-skill/1", title="A: [private title] # @demo", recipe=recipe)
    kit = portable(package, 7, private, language)
    raw = kit.bundle()
    meta = kit.describe()
    assert raw == portable(package, 7, private, language).bundle()
    assert meta["sha256"] == sha256(raw).hexdigest() and meta["bytes"] == len(raw)
    assert private not in str(meta) and package.title not in kit.entry
    with ZipFile(BytesIO(raw)) as z:
        paths = {"SKILL.md", REFERENCE, "agents/openai.yaml"}
        if isinstance(recipe, Camera):
            paths.add(FRAME_MAP)
            assert z.read(kit.name + "/" + FRAME_MAP).decode() == meta["frame_map"]
        else:
            assert meta["frame_map"] is None and FRAME_MAP not in kit.entry
        assert set(z.namelist()) == {kit.name + "/" + name for name in paths}
        policy = z.read(kit.name + "/agents/openai.yaml")
        assert policy.decode() == meta["host_policy"] == "policy:\n  allow_implicit_invocation: false\n"
        assert not permits_implicit(kit.entry, None)
        assert not permits_implicit(kit.entry.replace("disable-model-invocation: true", ""), policy)
        assert z.read(kit.name + "/SKILL.md").decode() == kit.entry
        assert json.loads(z.read(kit.name + "/" + REFERENCE)) == package.model_dump()
    selection = snapshot(ImportSpec(kind="zip"), [raw])
    report = inspect(selection, "7.0.0")
    assert report.package.name == kit.name
    assert report.metadata["declared_version"] == "7.0.0"
    assert report.metadata["guidance"] and not report.metadata["suggestible"]
    assert not report.metadata["dependencies"] and report.metadata["decision"] != "blocked"


def test_personal_model_workflows_do_not_export() -> None:
    package = Package(schema_version="cairvo-skill/1", title="Never publish the model", recipe=BUILTINS["animate"])
    with pytest.raises(StudioError, match="skill_export_unsupported"):
        portable(package, 1, "a" * 32, "en")


@pytest.mark.parametrize("edge", ["start", "end", "free"])
def test_transfer_map_matches_both_integer_rule_and_independent_rounding(edge: str) -> None:
    # Deliberately uneven intervals, endpoint holds, collisions and half frames.
    stamps = [0, 1700, 3575, 5000, 6583, 8280, 8300, 10000]
    body: dict[str, object] = {"tool": "camera/1", "points": [{"at": n, "zoom": 112, "x": 250, "y": 770} for n in stamps]}
    if edge != "free":
        body["hold"] = {"edge": edge, "frames": 8}
    camera = Camera.model_validate(body)
    kit = portable(Package(title="岚" * 80, schema_version="cairvo-skill/1", recipe=camera), 4, "b" * 32, "ko")
    assert kit.frame_map
    lookup = json.loads(kit.frame_map)
    assert set(lookup) == {str(n) for n in range(2, 289)}
    examples = json.loads(kit.entry.split("```json\n")[1].split("```")[0])
    assert examples == {str(n): lookup[str(n)] for n in range(24, 289, 24)}
    assert len(examples) == 12
    checked_context([{"name": kit.name, "version": "4.0.0", "instructions": kit.entry, "references": [{"path": FRAME_MAP, "text": kit.frame_map}, {"path": REFERENCE, "text": kit.reference}]}])
    for n in range(2, 289):
        if edge == "end":
            row = [int(t * (n - 8) / 8300 + 0.5) for t in stamps[:-1]] + [n - 1]
        elif edge == "start":
            row = [0] + [7 + int((t - 1700) * (n - 8) / 8300 + 0.5) for t in stamps[1:]]
        else:
            row = [int(t * (n - 1) / 10000 + 0.5) for t in stamps]
        if row == sorted(set(row)):
            assert lookup[str(n)] == row == [k.at for k in project(camera, Controls(), 0, n)]
        else:
            assert lookup[str(n)] is None
            with pytest.raises(StudioError):
                project(camera, Controls(), 0, n)


def test_real_orrery_motion_exports_the_rule_for_the_exact_edge_and_rejects_short_cuts() -> None:
    body = {"tool": "camera/1", "points": [{"at": n, "zoom": z, "x": 550, "y": 400} for n, z in [(0, 103), (5700, 132), (8300, 155), (10000, 155)]], "hold": {"edge": "end", "frames": 8}}
    camera = Camera.model_validate(body)
    kit = portable(Package(title="Motion", schema_version="cairvo-skill/1", recipe=camera), 2, "b" * 32, "zh")
    assert "[0, round((N-8)*57/83), N-8, N-1]" in kit.entry
    assert kit.frame_map
    rows = json.loads(kit.frame_map)
    assert [rows[str(n)] for n in [48, 72, 96, 8, 9]] == [[0, 27, 40, 47], [0, 44, 64, 71], [0, 60, 88, 95], None, None]
