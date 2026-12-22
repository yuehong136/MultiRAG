"""One explicitly authorised local camera alternative, scoped to the inspected pixels."""

from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import StudioMission, StudioShoot
from api.db.services import studio_missions as jobs
from api.db.services import studio_shoots
from api.db.services.artwork_store import digest, now
from api.db.services.studio_store import Actor, Json
from api.media.studio_direction import Direction
from api.media.studio_protocol import Cut, StudioError
from api.skills.usage import enabled

RULE = "framing/1"


def available(actor: Actor) -> bool:
    return jobs.sequence_enabled(actor) and enabled(actor.tenant_id, "repair")


def require(actor: Actor) -> None:
    if not available(actor):
        raise StudioError("repair_disabled", 403)


def _check_source(job: StudioShoot, stamp: Json, *, owner: str | None) -> None:
    if (
        studio_shoots.status(job) != "complete"
        or job.scope["cost"]["calls"]
        or len(job.receipt["items"]) != 1
        or job.id != stamp["shoot_id"]
        or job.scope["direction"]["target_id"] != stamp["target_id"]
        or job.scope["direction"]["action"] != "camera"
        or job.model_id
        or job.receipt.get("repair_from")
        or job.receipt.get("reframe_owner") != owner
    ):
        raise StudioError("repair_spent", 409)
    item = job.receipt["items"][0]
    check = item.get("inspection") or {}
    if (
        item.get("asset_id") != stamp["asset_id"]
        or check.get("status") != "checked"
        or check.get("frames") != check.get("expected")
        or any(check.get(k) != stamp.get(k) for k in ("target_id", "shoot_id", "asset_id", "digest", "proxy_digest", "variant"))
        or any(f["kind"] in ("black", "white", "flat", "flash", "length") for f in check["flags"])
    ):
        raise StudioError("evidence_changed", 409)


async def permit(db: AsyncSession, actor: Actor, pid: str, doc: Cut, targets: list[str], evidence: list[Json]) -> None:
    require(actor)
    selected = set(targets)
    items = [s for s in evidence if s["target_id"] in selected]
    if not selected or len(items) != len(selected) or {s["target_id"] for s in items} != selected:
        raise StudioError("mission_scope", 409)
    latest = {r.id: r.versions[-1].id for r in doc.book.roles} if doc.book else {}
    for c in doc.clips:
        if c.id in selected and (c.locked or (c.script and any(p.exception.strip() or latest.get(p.role_id) != p.version_id for p in c.script.pins))):
            raise StudioError("repair_protected", 409)
    for s, job in zip(items, await jobs.shoots(db, actor, pid, [s["shoot_id"] for s in items]), strict=True):
        _check_source(job, s, owner=None)


def qualified(proposal: Json, selected: list[str]) -> list[str]:
    """Conservative: a concern alone, a version change or missing comparison cannot trigger work."""
    targets = []
    findings = proposal.get("findings") or []
    by_id = {b["target_id"]: b for b in proposal["beats"]}
    others = {s["image"] for f in findings for s in f["samples"][1:]}
    for f in findings:
        tid = f["target_id"]
        if tid not in selected or not by_id[tid]["source"] or f["framing"] != "defect" or f["subject"] != "clear":
            continue
        original, *frames = f["samples"]
        own = {s["image"] for s in frames}
        cites = f["evidence"]
        if len(own) < 2 or not cites or cites[0] not in own or original["image"] not in cites:
            continue
        if len(findings) > 1 and (f["continuity"] != "clear" or not (others - own).intersection(cites)):
            continue
        targets.append(tid)
    return targets


def validate(actor: Actor, pid: str, plan: StudioMission, specs: list[Direction], *, automatic: bool) -> None:
    """Do not let the proposal widen a grant, even when replayed from storage."""
    scope = plan.scope
    evidence = scope["evidence"]
    proposal = plan.receipt["proposal"]
    ids = {s.target_id for s in specs}
    if not ids or any(s.action != "camera" or s.calls or s.model_id for s in specs):
        raise StudioError("mission_scope", 409)
    findings = proposal["findings"]
    if len(findings) != len(evidence) or any(any(f.get(k) != v for k, v in stamp.items()) for f, stamp in zip(findings, evidence, strict=True)):
        raise StudioError("evidence_changed", 409)
    if not ids <= {f["target_id"] for f in findings if f["framing"] in ("watch", "defect") and f["evidence"][0] in {s["image"] for s in f["samples"][1:]}}:
        raise StudioError("mission_scope", 409)
    if not scope["selection"].get("reframe"):
        return
    require(actor)
    if scope.get("repair_rule") != RULE or jobs.identity(actor, pid, "plan", {k: v for k, v in scope.items() if k != "proof"}) != scope["proof"]:
        raise StudioError("evidence_changed", 409)
    if automatic:
        if scope["expires"] <= now().timestamp():
            raise StudioError("plan_expired", 409)
        if ids != set(qualified(proposal, scope["selection"]["reframe"])):
            raise StudioError("mission_scope", 409)


async def reserve(db: AsyncSession, actor: Actor, plan: StudioMission, batch: StudioMission, specs: list[Direction], children: list[StudioShoot], *, automatic: bool) -> None:
    """Serialize even two different review plans for the same source take under the project lock."""
    stamps = {s["target_id"]: s for s in plan.scope["evidence"]}
    for spec, child in zip(specs, children, strict=True):
        stamp = stamps[spec.target_id]
        source = await studio_shoots.find(db, actor, plan.project_id, stamp["shoot_id"], lock=True)
        if child.receipt.get("review") != plan.id:
            raise StudioError("plan_changed", 409)
        if automatic:
            _check_source(source, stamp, owner=None)
            if source.scope["direction"]["keys"] == spec.persist()["keys"]:
                raise StudioError("repair_unchanged", 409)
            source.receipt = {**source.receipt, "reframe_owner": batch.id}
        child.receipt = {**child.receipt, "repair_from": {"source": source.id, "automatic": automatic, "rule": RULE, "binding": digest(stamp)}}


async def authorize(db: AsyncSession, actor: Actor, child: StudioShoot) -> None:
    origin = child.receipt.get("repair_from")
    if not origin or not origin["automatic"]:
        return
    require(actor)
    plan = await jobs.find(db, actor, child.project_id, child.receipt["review"])
    stamp = next((s for s in plan.scope["evidence"] if s["shoot_id"] == origin["source"]), None)
    if (
        not stamp
        or digest(stamp) != origin["binding"]
        or origin["rule"] != RULE
        or plan.scope.get("repair_rule") != RULE
        or plan.receipt.get("trial_id") != child.receipt["reservation"]
        or plan.revision_id != child.revision_id
        or stamp["target_id"] != child.scope["direction"]["target_id"]
    ):
        raise StudioError("evidence_changed", 409)
    if plan.scope["expires"] <= now().timestamp():
        raise StudioError("plan_expired", 409)
    source = await studio_shoots.find(db, actor, child.project_id, origin["source"])
    _check_source(source, stamp, owner=child.receipt["reservation"])
