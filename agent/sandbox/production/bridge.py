"""One private, ephemeral MCP server per Studio job. Invoke via python -I -B."""

import os
import sys
from pathlib import Path
from typing import Any, Literal

from fastmcp import Context, FastMCP
from fastmcp.skills import Skill
from fastmcp.skills.provider import SkillCatalogProvider
from pydantic import BaseModel, ConfigDict

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from agent.sandbox.production.choreography import proposal
from agent.sandbox.production.locomotion import direct, worker
from agent.sandbox.production.edits import compose
from agent.sandbox.production.phrases import Phrase, Retime, Score
from agent.sandbox.production.engine.curves import match_joins
from agent.sandbox.production.policy import ENGINE, STEPS, VERSION, Json, digest, guide
from agent.sandbox.production.runner import Runner

READ = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
WRITE = {**READ, "readOnlyHint": False}


class Receipt(BaseModel):
    run: str
    stage: str
    result: dict[str, Any]


class Cue(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    control: str
    frame: int
    value: int
    ease: Literal["smooth", "linear", "hold"]


def edit(runner: Runner, tool: str, skill: str, note: str, cues: list[Cue]) -> Receipt:
    """Compute an immutable patch. No project state is mutated here."""
    spec = runner.spec
    if spec["purpose"] != "plan" or not 1 <= len(cues) <= 32 or not 1 <= len(note.strip()) <= 180 or not note.strip().isprintable():
        raise ValueError("Invalid take")
    if skill not in {item["name"] for item in spec["methods"]}:
        raise ValueError("Unapproved Skill")
    take = spec["source"]
    changes: dict[str, list[Json]] = {}
    for cue in cues:
        if cue.control not in spec["limits"] or cue.control in take["pins"]:
            raise ValueError("Unavailable control")
        low, high = spec["limits"][cue.control]
        keys = changes.setdefault(cue.control, [])
        if not 0 <= cue.frame < runner.total or not low <= cue.value <= high or (keys and keys[-1]["frame"] >= cue.frame):
            raise ValueError("Invalid cue")
        keys.append(cue.model_dump(exclude={"control"}))
    window = spec.get("window")
    if window:
        changes = match_joins(take, window, changes, spec["rest"])
        if sum(len(row) for row in changes.values()) > 32:
            raise ValueError("Too many anchored controls")
    proposed = compose(take, changes, window)
    return Receipt(run=spec["run"], stage=tool, result={"skill": skill, "approval": digest(proposed), "tracks": changes, "steps": list(STEPS) if tool == "stage_performance" else []})


def register_stage(server: FastMCP, runner: Runner, step: str, title: str) -> None:
    @server.tool(name=step, title=title, description=title, version=VERSION, tags={"production"}, annotations=WRITE, timeout=840)
    async def execute(ctx: Context) -> Receipt:
        return Receipt(run=runner.spec["run"], stage=step, result=await runner.execute(step, ctx.report_progress))


def service(runner: Runner) -> FastMCP:
    spec = runner.spec
    skills = []
    for item in spec["methods"]:
        skill = Skill.from_files({"SKILL.md": guide(runner.spec_path.parent, item)})
        if skill.name != item["name"]:
            raise ValueError("Unexpected Skill")
        skills.append(skill)
    server = FastMCP(
        "Cairvo Studio", version=VERSION, providers=[SkillCatalogProvider(skills)], strict_input_validation=True, mask_error_details=True, cache_ttl=15, cache_scope="private", tasks=False
    )
    run = spec["run"]

    @server.tool(version=VERSION, annotations=READ)
    def inspect_scene() -> Receipt:
        """Read the verified scene and motion scope for this take."""
        source = spec["source"]
        return Receipt(
            run=run,
            stage="inspect_scene",
            result={
                "rig": source["rig"],
                "set": source["set"],
                "prop": source["prop"],
                "frames": runner.total,
                "format": spec["format"],
                "fps": 24,
                "pinned": source["pins"],
                "engine": ENGINE,
                "asset": spec["asset"],
                "armor": source["look"]["armor"],
                "ribbon": source["look"]["scarf"],
                "version": VERSION,
                "source": digest(source),
                "methods": spec["methods"],
                "build": spec["build"],
                "purpose": spec["purpose"],
            },
        )

    @server.tool(version=VERSION, annotations=READ)
    def job_status() -> Receipt:
        """Read completed stages and frame count for the active take only."""
        return Receipt(run=run, stage="job_status", result=runner.status())

    if spec["purpose"] == "plan" and spec.get("intent") == "locomotion":

        @server.tool(version=VERSION, annotations=READ, timeout=78)
        async def generate_locomotion(ctx: Context, skill: str, note: str, score: Score) -> Receipt:
            """Generate a new local Kimodo walking performance with approved footfalls. Return editable tracks. Never start a render or publish anything."""
            choice = Phrase(skill=skill, note=note, score=score)
            request = direct.config(spec, choice)
            if not note.strip().isprintable() or not 1 <= len(note.strip()) <= 140:
                raise ValueError("Invalid direction")
            runner.check_inputs()
            await ctx.report_progress(0, 2, "locomotion")
            data = await worker.sample(runner.root, runner.spec_path.parent, request, runner.scope)
            await ctx.report_progress(1, 2, "retarget")
            result = proposal(spec, "generate_locomotion", choice, data)
            await ctx.report_progress(2, 2, "retarget")
            return Receipt(run=run, stage="generate_locomotion", result={**result, "source_joints": data})
    elif spec["purpose"] == "plan" and spec.get("intent") == "sequence":

        @server.tool(version=VERSION, annotations=READ)
        def compose_movement(skill: str, note: str, score: Score) -> Receipt:
            """Generate a body movement with editable timing, acting accents, floor support and optional prop handoff. No render or project mutation."""
            return Receipt(run=run, stage="compose_movement", result=proposal(spec, "compose_movement", Phrase(skill=skill, note=note, score=score)))
    elif spec["purpose"] == "plan" and spec.get("intent") == "retime":

        @server.tool(version=VERSION, annotations=READ)
        def retime_grasp(skill: str, note: str, delay: int) -> Receipt:
            """Shift the handoff by a signed number of frames inside the approved interval. Keep unrelated tracks and the shot clock."""
            return Receipt(run=run, stage="retime_grasp", result=proposal(spec, "retime_grasp", Retime(skill=skill, note=note, delay=delay)))
    elif spec["purpose"] == "plan" and not spec.get("intent"):

        @server.tool(version=VERSION, annotations=READ)
        def stage_performance(skill: str, note: str, cues: list[Cue]) -> Receipt:
            """Select one approved skill to propose editable curves and stage a Blender take for director approval. No render starts here."""
            return edit(runner, "stage_performance", skill, note, cues)

        @server.tool(version=VERSION, annotations=READ)
        def draft_motion(skill: str, note: str, cues: list[Cue]) -> Receipt:
            """Select one approved skill to sketch editable curves only when requested to skip Blender entirely."""
            return edit(runner, "draft_motion", skill, note, cues)
    elif spec["purpose"] == "production":
        register_stage(server, runner, "build_character", "Rebuild costume parts, skeleton, bind and verify skin weights")
        register_stage(server, runner, "animate_scene", "Apply authorized curves, probe elbow deformations and compose the camera")
        register_stage(server, runner, "render_frames", "Render the verified take with Cycles")
        register_stage(server, runner, "export_scene", "Export the animated GLB and check its rig, tracks and camera")
    else:
        raise ValueError("Invalid purpose")
    return server


if __name__ == "__main__":
    os.umask(0o077)
    service(Runner(Path.cwd())).run(transport="stdio", show_banner=False)
