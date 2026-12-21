"""Produce a reversible editor audition from selected, server-issued results. Never write a revision here."""

from sqlalchemy.ext.asyncio import AsyncSession

from api.db.services import studio_evidence, studio_runs, studio_shoots, studio_store
from api.db.services import studio_missions as jobs
from api.db.services.artwork_store import digest
from api.db.services.studio_store import Actor, Json
from api.media.studio_mission import Assembly, Scope
from api.media.studio_protocol import Cut, Edit, StudioError, Take


async def preview(db: AsyncSession, actor: Actor, pid: str, mid: str, match: str, body: Assembly) -> Json:
    row = await jobs.find(db, actor, pid, mid)
    if row.kind != "batch":
        raise StudioError("mission_not_ready", 409)
    if row.scope["selection"].get("methods"):
        await jobs.methods(db, actor, Scope.model_validate(row.scope["selection"]))
    doc = await studio_runs.current(db, actor, pid, row.revision_id, match)
    steps = {s["shoot_id"]: s for s in row.receipt["steps"] if s["state"] not in ("pending", "skipped")}
    members = {sid: s["target_id"] for sid, s in steps.items()}
    selected = {p.shoot_id: p.variant for p in body.picks}
    if not selected.keys() <= members.keys():
        raise StudioError("mission_scope", 409)
    layers = {l.id: l for l in doc.board.layers}
    clips = {c.id: c for c in doc.clips}
    shots = {s.id: s for s in doc.shots}
    retained = {s["reused"]["asset_id"] for sid, s in steps.items() if sid in selected and s.get("reused")}
    assets = await actor.assets(db, pid, retained) if retained else {}
    # Stable order, even if the reviewer selects placements backwards.
    for child in await jobs.shoots(db, actor, pid, [sid for sid in members if sid in selected]):
        direction = child.scope["direction"]
        target = members[child.id]
        index = selected[child.id]
        items = studio_shoots.view(child)["items"]
        if (
            not child.approval_id
            or child.receipt.get("reservation") != jobs.reservation_owner(row, steps[child.id], child)
            or child.revision_id != row.revision_id
            or direction["target_id"] != target
            or index >= len(items)
            or items[index]["state"] != "complete"
            or not items[index].get("asset_id")
        ):
            raise StudioError("mission_not_ready", 409)
        asset_id = items[index]["asset_id"]
        if stamp := steps[child.id].get("reused"):
            source = assets.get(asset_id)
            if not source or any(stamp.get(k) != v for k, v in studio_evidence.candidate(child, index, source).stamp().items()):
                raise StudioError("evidence_changed", 409)
        if target in clips:
            clip = clips[target]
            if direction["action"] not in ("camera", "edit", "motion") or direction["start"] != 0 or direction["end"] != clip.frames or clip.locked:
                raise StudioError("mission_scope", 409)
            shot = shots[clip.shot_id]
            if len(shot.takes) >= 32:
                raise StudioError("take_limit", 409)
            take = Take(id=digest(["studio-audition", mid, child.id, index])[:32], asset_id=asset_id)
            shot.takes.append(take)
            clip.take_id = take.id
            clip.in_frame = 0
        elif target in layers:
            layer = layers[target]
            if layer.kind == "text" and direction["action"] == "layout" and direction["text_id"] == target:
                # Keep the existing layer, type and position. The flattened preview is only for comparison.
                layer.text = direction["variants"][index]["caption"]
            elif layer.kind == "image" and direction["action"] == "edit":
                layer.asset_id = asset_id
            else:
                raise StudioError("mission_scope", 409)
        else:
            raise StudioError("mission_scope", 409)
    candidate = Cut.model_validate(doc.model_dump())
    rev = await actor.revision(db, pid, row.revision_id)
    edit = Edit(label="Studio", document=candidate)
    check = await studio_store.preview(db, actor, pid, rev.branch_id, match, edit)
    delta = check["impact"]
    if delta["duration"] != delta["previous_duration"] or not {x["id"] for x in delta["placements"]} <= {members[k] for k in selected}:
        raise StudioError("mission_scope", 409)
    return {"document": candidate.model_dump(), "base": check["base"], "impact": delta, "dispatches": 0}
