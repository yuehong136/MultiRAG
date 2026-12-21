"""Resolve evidence from the actual approved candidate, never from a client path or a generated prompt."""

import asyncio
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import StudioAsset, StudioShoot, async_db_connection
from api.db.services import studio_missions as jobs
from api.db.services import studio_shoots
from api.db.services.studio_lease import Lease
from api.db.services.studio_store import Actor, Json
from api.media import studio_quality, studio_storage
from api.media.studio_direction import Target, locate
from api.media.studio_footage import Footage
from api.media.studio_protocol import Cut, StudioError
from common.asyncio_utils import LoopLocalSemaphore, finish_owned_work

_pool = LoopLocalSemaphore(2)


def thumbnail(frame: bytes) -> bytes:
    with Image.open(BytesIO(frame)) as im, BytesIO() as out:
        im.thumbnail((512, 512), Image.Resampling.LANCZOS)
        im.convert("RGB").save(out, format="JPEG", quality=82)
        return out.getvalue()


@dataclass(frozen=True, slots=True, repr=False)
class Candidate:
    target: str
    shoot: str
    index: int
    asset: str
    digest: str
    proxy: Json
    video: bool
    frames: int
    expected: int
    moving: bool

    def stamp(self) -> Json:
        return {"target_id": self.target, "shoot_id": self.shoot, "variant": self.index, "asset_id": self.asset, "digest": self.digest, "proxy_digest": self.proxy["sha256"]}

    def sample(self) -> list[int]:
        return sorted({0, (self.frames - 1) // 2, self.frames - 1})

    def inspect(self, space: str) -> Json:
        with TemporaryDirectory(prefix="studio-quality-") as root:
            path = Path(root) / "review"
            studio_storage.restore(space, self.proxy, path)
            return {**self.stamp(), "status": "checked", **studio_quality.analyze(path, self.video, self.expected, self.moving)}

    def stills(self, space: str, framing: Target, positions: list[int]) -> tuple[bytes, ...]:
        with TemporaryDirectory(prefix="studio-evidence-") as root:
            path = Path(root) / "review"
            studio_storage.restore(space, self.proxy, path)
            target = Target("v1", self.asset, framing.size, 0, self.frames, framing.fit, 0)
            source = Footage(target, path, self.video)
            return tuple(thumbnail(source.still(index)) for index in positions)


def candidate(job: StudioShoot, i: int, asset: StudioAsset) -> Candidate:
    item = job.receipt["items"][i]
    origin = asset.origin
    spec = job.scope["direction"]
    count = asset.properties["frames"] if asset.kind == "video" else 1
    if (
        not job.approval_id
        or item.get("asset_id") != asset.id
        or item["state"] != "complete"
        or asset.tenant_id != job.tenant_id
        or asset.owner_id != job.owner_id
        or asset.project_id != job.project_id
        or origin.get("kind") != "shoot"
        or origin.get("source_id") != job.id
        or origin.get("index") != i
        or origin.get("raw") is not False
        or origin.get("revision_id") != job.revision_id
        or origin.get("action") != spec["action"]
        or asset.kind not in ("image", "video")
        or not 1 <= count <= studio_quality.MAX_COUNT
    ):
        raise StudioError("evidence_changed", 409)
    return Candidate(spec["target_id"], job.id, i, asset.id, asset.digest, asset.files["proxy"], asset.kind == "video", count, spec["end"] - spec["start"], spec["action"] in ("camera", "motion"))


async def _read(db: AsyncSession, actor: Actor, pid: str, job: StudioShoot, i: int) -> Candidate:
    if not 0 <= i < len(job.receipt["items"]):
        raise StudioError("mission_scope", 409)
    aid = job.receipt["items"][i].get("asset_id")
    if not aid:
        raise StudioError("mission_not_ready", 409)
    return candidate(job, i, (await actor.assets(db, pid, {aid}))[aid])


async def _measure(actor: Actor, clip: Candidate) -> Json:
    space = studio_storage.bucket(actor.tenant_id, actor.owner_id)
    async with _pool:
        return await finish_owned_work(asyncio.to_thread(clip.inspect, space))


async def automatic(lease: Lease, i: int) -> None:
    """Asset publication is durable before evaluation. Decoder failure must never trigger another generation."""
    if not jobs.sequence_enabled(lease.actor):
        return
    async with async_db_connection() as db:
        job = await lease.row(db)
        item = job.receipt["items"][i]
        if item.get("state") != "complete" or not item.get("asset_id"):
            return
        clip = await _read(db, lease.actor, lease.pid, job, i)
    try:
        report = await _measure(lease.actor, clip)
    except (StudioError, ValueError, OSError):
        report = {**clip.stamp(), "status": "unavailable"}
    await lease.update(i, inspection=report)


async def recheck(db: AsyncSession, actor: Actor, pid: str, sid: str, i: int) -> Json:
    """Rebuild a missing report on an existing take without starting a shoot."""
    jobs.require_sequence(actor)
    job = await studio_shoots.find(db, actor, pid, sid)
    if studio_shoots.status(job) in studio_shoots.ACTIVE:
        raise StudioError("job_busy", 409)
    clip = await _read(db, actor, pid, job, i)
    await db.commit()
    report = await _measure(actor, clip)
    jobs.require_sequence(actor)
    await actor.project(db, pid, lock=True)
    job = await studio_shoots.find(db, actor, pid, sid, lock=True)
    if studio_shoots.status(job) in studio_shoots.ACTIVE or (await _read(db, actor, pid, job, i)).stamp() != clip.stamp():
        raise StudioError("evidence_changed", 409)
    items = list(job.receipt["items"])
    items[i] = {**items[i], "inspection": report}
    job.receipt = {**job.receipt, "items": items}
    await db.commit()
    return report


async def frame(db: AsyncSession, actor: Actor, pid: str, sid: str, i: int, at: int, proof: str) -> bytes:
    jobs.require_sequence(actor)
    job = await studio_shoots.find(db, actor, pid, sid)
    clip = await _read(db, actor, pid, job, i)
    if clip.proxy["sha256"] != proof or not 0 <= at < clip.frames:
        raise StudioError("evidence_changed", 409)
    doc = Cut.model_validate((await actor.revision(db, pid, job.revision_id)).document)
    target = locate(doc, clip.target, read_only=True)
    await db.commit()
    space = studio_storage.bucket(actor.tenant_id, actor.owner_id)
    async with _pool:
        return (await finish_owned_work(asyncio.to_thread(clip.stills, space, target, [at])))[0]
