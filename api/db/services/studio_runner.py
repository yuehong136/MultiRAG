"""Execute approved trials. Retrieval can re-poll or re-copy, never reconstruct a paid request."""

import asyncio
import logging
from contextlib import aclosing, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from api.db.db_models import StudioShoot, async_db_connection
from api.db.services import studio_adapters as adapters
from api.db.services import studio_assets, studio_evidence, studio_shoots
from api.db.services.artwork_store import digest
from api.db.services.studio_inputs import Material, Scene
from api.db.services.studio_lease import Lease
from api.db.services.studio_store import Actor, Json
from api.media import edit_pixels
from api.media import studio_footage as footage
from api.media import studio_storage as storage
from api.media.artwork_pixels import PixelError
from api.media.studio_board import paint
from api.media.studio_codec import MAX_UPLOAD
from api.media.studio_direction import Direction, variant_board
from api.media.studio_protocol import StudioError
from common import video_providers
from common.asyncio_utils import LoopLocalSemaphore, finish_owned_work
from common.video_protocol import VideoError, VideoProgress

_log = logging.getLogger(__name__)
_pool = LoopLocalSemaphore(4)


def _copy_spec(job: StudioShoot) -> Direction:
    # Only typed geometry and bindings survive a process loss. The opaque value
    # satisfies schema validation but must never reach any model.
    fields = job.scope["direction"]
    variants = [{**v, "prompt": "[retrieve only]" if job.model_id else ""} for v in fields["variants"]]
    return Direction.model_validate({**fields, "variants": variants})


async def _publish(lease: Lease, spec: Direction, i: int, file: Path, *, raw: bool = False) -> Json:
    key = f"@trial-{lease.sid}-{i}-{'raw' if raw else 'take'}"
    origin = {"kind": "shoot", "revision_id": spec.revision_id, "source_id": lease.sid, "action": spec.action, "index": i, "raw": raw}
    prefix = {"frame": "Frame", "layout": "Layout", "edit": "Still", "camera": "Camera", "motion": "Motion"}[spec.action]
    name = f"{prefix} {lease.sid[:5]} · {chr(65 + i)}{' · Source' if raw else ''}{file.suffix}"
    await lease.authority()
    async with async_db_connection() as db:
        return await studio_assets._publish(db, lease.actor, lease.pid, key, digest(origin), file, name, origin)


async def _stage(lease: Lease, scene: Scene, i: int, file: Path) -> None:
    pending: list[Json] = []
    try:
        mime = "image/png" if file.suffix == ".png" else "video/mp4"
        staged = await finish_owned_work(asyncio.to_thread(storage.put, scene.space, file, mime, pending))
        # If the commit result is unknown, retain the bytes for reconciliation.
        pending.clear()
        await lease.update(i, state="copying", staged=staged)
    finally:
        if pending:
            await finish_owned_work(storage.discard(scene.space, pending))


async def _copy(lease: Lease, scene: Scene, spec: Direction, material: Material, i: int, root: Path, source: Path | None = None) -> None:
    item = await lease.read(i)
    staged = item.get("staged")
    needs_movie = spec.action == "motion" or (spec.action == "edit" and spec.mode == "mask" and material.clip().video and spec.frames > 1)
    if not item.get("raw_id"):
        if source is None:
            if not staged:
                raise StudioError("source_missing", 404)
            source = root / ("source.mp4" if spec.action == "motion" else "source.png")
            await finish_owned_work(asyncio.to_thread(storage.restore, scene.space, staged, source))
        published = await _publish(lease, spec, i, source, raw=needs_movie)
        if needs_movie:
            item = await lease.update(i, raw_id=published["id"], state="copying", staged=None)
        else:
            await lease.update(i, asset_id=published["id"], state="complete", staged=None, error=None)
        if staged:
            await finish_owned_work(storage.discard(scene.space, [staged]))
        if not needs_movie:
            return
    # Keep the complete generated movie or edited still as an independent,
    # reusable asset before deriving a range-specific candidate.
    raw_id = item["raw_id"]
    async with async_db_connection() as db:
        original = (await lease.actor.assets(db, lease.pid, {raw_id}))[raw_id]
        if original.kind != ("video" if spec.action == "motion" else "image"):
            raise StudioError("invalid_media")
        frames = original.properties["frames"]
        proxy = original.files["proxy"]
    local = root / ("full.mp4" if frames else "frame.png")
    await finish_owned_work(asyncio.to_thread(storage.restore, scene.space, proxy, local))
    dest = root / "take.mp4"
    await finish_owned_work(asyncio.to_thread(footage.conform, material.clip(), spec, local, frames, dest))
    result = await _publish(lease, spec, i, dest)
    await lease.update(i, state="complete", asset_id=result["id"], error=None)


async def _download(progress: VideoProgress, dest: Path) -> None:
    if not progress.stream:
        raise StudioError("video_transfer_failed", 502)
    with dest.open("wb") as handle:
        received = 0
        async for block in progress.stream():
            received += len(block)
            if received > MAX_UPLOAD:
                raise StudioError("media_too_large", 413)
            await finish_owned_work(asyncio.to_thread(handle.write, block))
        if not received:
            raise StudioError("video_transfer_failed", 502)


async def _motion(lease: Lease, scene: Scene, material: Material, i: int, root: Path, operation: str | None) -> Path:
    assert scene.adapter
    dest = root / "generated.mp4"
    async with aclosing(video_providers.get_client(scene.adapter.video())) as client:
        if not operation:
            if not material.video:
                raise StudioError("paid_retry_forbidden", 409)
            submitted = await client.submit(material.video)
            operation = submitted.operation_id
            await finish_owned_work(lease.update(i, state="submitted", operation=operation, progress=submitted.state))
        for step in range(120):
            if step:
                await asyncio.sleep(min(5, step + 1))
            await lease.authority()
            progress = await client.poll(operation)
            if progress.state in ("queued", "running"):
                if (await lease.read(i)).get("progress") != progress.state:
                    await lease.update(i, progress=progress.state)
                continue
            if progress.state != "succeeded":
                await lease.update(i, state="failed", progress=progress.state, error="video_" + progress.state)
                raise StudioError("video_" + progress.state, 422)
            tokens = progress.total_tokens
            rate = scene.plan["cost"]["rate"]
            await lease.update(
                i, state="copying", progress="succeeded", tokens=tokens, currency="CNY", cost_micros=tokens * rate if tokens else None, source=scene.plan["cost"]["source"], settled=True
            )
            await _download(progress, dest)
            return dest
    raise StudioError("video_pending", 409)


async def _generate(lease: Lease, scene: Scene, spec: Direction, material: Material, i: int, root: Path) -> Path | None:
    dest = root / "take.png"
    if spec.action == "ideas":
        assert scene.adapter
        if scene.plan.get("skill", {}).get("tool") == "choreo/1":
            content = await adapters.ideas(scene.adapter, spec, False, camera=True)
        else:
            content = await adapters.ideas(scene.adapter, spec, scene.target.track == "board")
        await lease.update(i, state="failed" if content.get("error") else "complete", **content)
        return None
    if spec.action == "edit":
        assert scene.adapter and material.parts
        result = await adapters.edit(lease.actor, scene.adapter, lease.sid, spec, i, material.parts, material.refs or [])
        await lease.update(i, state="copying", **adapters.measured(scene.adapter, spec, result, scene.plan["cost"]))
        image = await finish_owned_work(asyncio.to_thread(edit_pixels.finish, material.parts, result))
        await finish_owned_work(asyncio.to_thread(dest.write_bytes, image.images[0].data))
    elif spec.action == "frame":
        still = await finish_owned_work(asyncio.to_thread(material.clip().still, spec.frame))
        await finish_owned_work(asyncio.to_thread(dest.write_bytes, still))
    elif spec.action == "camera":
        dest = root / "camera.mp4"
        await finish_owned_work(asyncio.to_thread(footage.camera, material.clip(), spec, dest))
    elif spec.action == "layout":
        board = variant_board(scene.doc.board, spec, i)
        await finish_owned_work(asyncio.to_thread(paint, board, material.files, dest))
    else:
        return await _motion(lease, scene, material, i, root, None)
    return dest


async def _item(lease: Lease, spec: Direction, i: int, root: Path, copy: bool) -> None:
    scene = await lease.scene(spec, copy=copy)
    dest: Path | None
    material = await finish_owned_work(asyncio.to_thread(scene.restore, root, spec, copy_only=copy))
    if copy:
        item = await lease.read(i)
        if item.get("raw_id") or item.get("staged"):
            await _copy(lease, scene, spec, material, i, root)
            return
        if spec.action != "motion" or not item.get("operation"):
            raise StudioError("paid_retry_forbidden", 409)
        dest = await _motion(lease, scene, material, i, root, item["operation"])
    else:
        # The final check is after potentially expensive media preparation.
        scene = await lease.scene(spec, dispatch=i)
        dest = await _generate(lease, scene, spec, material, i, root)
        if dest is None:
            return
    if spec.calls:
        await _stage(lease, scene, i, dest)
    await _copy(lease, scene, spec, material, i, root, dest)


async def _failed(lease: Lease, i: int, exc: Exception) -> None:
    item = await lease.read(i)
    if item["state"] in ("complete", "failed"):
        return
    code = exc.code if isinstance(exc, (StudioError, VideoError)) else str(exc) if isinstance(exc, PixelError) else "trial_failed"
    state = "failed"
    if studio_shoots.recoverable(item):
        state = "recoverable"
    elif item["state"] == "copying" and item.get("submitted"):
        state, code = "uncertain", "trial_copy_failed"
    elif code == "stopped":
        state = "stopped"
    elif item["state"] == "sending" and code not in ("refused", "invalid_parameters", "provider_rejected", "video_upstream_rejected", "invalid_first_frame", "invalid_video_request"):
        state, code = "uncertain", "dispatch_unknown"
    await lease.update(i, state=state, error=code)


async def run(actor: Actor, pid: str, sid: str, direction: Direction | None = None, *, restart_epoch: int = 0) -> None:
    copy = direction is None
    try:
        async with _pool:
            claimed = await Lease.claim(actor, pid, sid, copy=copy, restart_epoch=restart_epoch)
            if not claimed:
                return
            lease, job = claimed
            heartbeat = asyncio.create_task(lease.heartbeat())
            try:
                spec = direction if direction is not None else _copy_spec(job)
                for i, item in enumerate(job.receipt["items"]):
                    if copy and not studio_shoots.recoverable(item):
                        continue
                    try:
                        with TemporaryDirectory(prefix="studio-shoot-") as directory:
                            await _item(lease, spec, i, Path(directory), copy)
                        try:
                            await studio_evidence.automatic(lease, i)
                        except Exception as exc:
                            # Already published. A failed optional measurement must not cancel other authorized takes.
                            _log.warning("Studio local assessment unavailable type=%s", type(exc).__name__)
                    except Exception as exc:
                        _log.info("Studio trial stopped type=%s", type(exc).__name__)
                        await _failed(lease, i, exc)
                        # Even a definite rejection can affect later samples.
                        break
            finally:
                heartbeat.cancel()
                with suppress(asyncio.CancelledError, StudioError):
                    await heartbeat
                await finish_owned_work(lease.release())
    except Exception as exc:
        _log.warning("Studio trial receipt interrupted type=%s", type(exc).__name__)
