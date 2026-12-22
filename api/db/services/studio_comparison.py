"""Resolve the exact reviewed originals and their local alternatives. Read-only, including on replay."""

from sqlalchemy.ext.asyncio import AsyncSession

from api.db.services import studio_evidence, studio_reframe
from api.db.services import studio_missions as jobs
from api.db.services.artwork_store import digest
from api.db.services.studio_store import Actor, Json, asset_view
from api.media.studio_protocol import Cut, StudioError


async def read(db: AsyncSession, actor: Actor, pid: str, mid: str, bid: str) -> Json:
    jobs.require_sequence(actor)
    batch = await jobs.find(db, actor, pid, mid)
    rev = await actor.revision(db, pid, batch.revision_id)
    if rev.branch_id != bid:
        raise StudioError("mission_unavailable", 404)
    scope = batch.scope["selection"]
    source = scope.get("inspect_id")
    if batch.kind != "batch" or not source or not batch.parent_id or jobs.state(batch) in jobs.LIVE:
        raise StudioError("mission_not_ready", 409)
    plan = await jobs.find(db, actor, pid, batch.parent_id)
    if (
        plan.kind != "plan"
        or jobs.state(plan) != "ready"
        or plan.parent_id != source
        or plan.revision_id != rev.id
        or plan.scope["selection"] != scope
        or jobs.identity(actor, pid, "plan", {k: v for k, v in plan.scope.items() if k != "proof"}) != plan.scope["proof"]
    ):
        raise StudioError("evidence_changed", 409)
    doc = Cut.model_validate(rev.document)
    proposal = plan.receipt["proposal"]
    findings = proposal["findings"]
    stamps = {s["target_id"]: s for s in plan.scope["evidence"]}
    changed = [s["target_id"] for s in batch.receipt["steps"] if s["state"] not in ("pending", "skipped")]
    if (
        not changed
        or not set(changed) <= stamps.keys()
        or len(set(changed)) != len(changed)
        or list(stamps) != [f["target_id"] for f in findings]
        or set(stamps) != set(scope["targets"])
        or any(any(f.get(k) != v for k, v in stamps[f["target_id"]].items()) for f in findings)
    ):
        raise StudioError("evidence_changed", 409)

    await studio_evidence.verify_repair(db, actor, pid, doc, plan, set(changed))
    current = await studio_evidence.reviewed(db, actor, pid, doc, mid, rev.id, changed)
    previous = await jobs.shoots(db, actor, pid, [s["shoot_id"] for s in stamps.values()])
    revised = await jobs.shoots(db, actor, pid, [c.shoot for c in current])
    originals = {s.scope["direction"]["target_id"]: s for s in previous}
    automatic = plan.receipt.get("trial_id") == mid
    if automatic and (plan.scope.get("repair_rule") != studio_reframe.RULE or not set(changed) <= set(studio_reframe.qualified(proposal, scope.get("reframe", [])))):
        raise StudioError("evidence_changed", 409)
    for tid, child in zip(changed, revised, strict=True):
        old = originals[tid]
        expected = {"source": old.id, "automatic": automatic, "rule": studio_reframe.RULE, "binding": digest(stamps[tid])}
        if (
            child.receipt.get("review") != plan.id
            or child.receipt.get("repair_from") != expected
            or child.scope["direction"]["action"] != "camera"
            or (automatic and old.receipt.get("reframe_owner") != mid)
        ):
            raise StudioError("evidence_changed", 409)
    before = [s.receipt["items"][0]["inspection"] for s in previous]
    after = [s.receipt["items"][0]["inspection"] for s in revised]
    clips = {c.id: c for c in doc.clips}
    exceptions = [c.id for c in doc.clips if c.id in stamps and c.script and any(p.exception.strip() for p in c.script.pins)]
    retainable = [
        f["target_id"]
        for f, report in zip(findings, before, strict=True)
        if f["target_id"] not in changed
        and not clips[f["target_id"]].locked
        and f["verdict"] == "clear"
        and not report["flags"]
        and report["frames"] == report["expected"] == clips[f["target_id"]].frames
    ]
    comparison = {
        "mission_id": mid,
        "branch_id": bid,
        "revision_id": rev.id,
        "origin_id": source,
        "report_id": plan.id,
        "rule": studio_reframe.RULE,
        "automatic": automatic,
        "findings": findings,
        "before": before,
        "after": after,
        "exceptions": exceptions,
        "retainable": retainable,
    }
    assets = await actor.assets(db, pid, {s["asset_id"] for s in before})
    return {**comparison, "proof": jobs.identity(actor, pid, "comparison", comparison), "assets": [asset_view(assets[s["asset_id"]]) for s in before]}
