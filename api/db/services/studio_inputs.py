"""Freeze the authorised source selection and recheck it before each external dispatch."""

import asyncio
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import StudioAsset
from api.db.services import studio_adapters as adapters
from api.db.services import studio_skills
from api.db.services.artwork_store import digest
from api.db.services.image_capabilities import image_capabilities
from api.db.services.studio_store import Actor, Json, etag_match
from api.media import edit_pixels
from api.media import studio_storage as storage
from api.media.artwork_pixels import PixelError
from api.media.model_use import hold_registration
from api.media.studio_board import paint
from api.media.studio_direction import ADAPTER, MAX_SECONDS, Direction, Target, Variant, bind, locate, variant_board
from api.media.studio_footage import Footage, check_mask, image_parts, reference, video_spec
from api.media.studio_protocol import FPS, Cut, StudioError
from api.media.studio_recipe import ToolCheck
from api.media.studio_skill_compile import guided_action
from common.asyncio_utils import LoopLocalSemaphore, finish_owned_work
from common.image_providers import InputImage
from common.video_protocol import VideoSpec
from core.llm import ImageGenerationModel

_capacity = LoopLocalSemaphore(3)


@dataclass(slots=True, repr=False)
class Material:
    files: dict[str, Path]
    source: Footage | None
    parts: edit_pixels.Parts | None = None
    refs: list[InputImage] | None = None
    video: VideoSpec | None = None
    selected: int | None = None

    def clip(self) -> Footage:
        if not self.source:
            raise StudioError("source_missing", 404)
        return self.source


@dataclass(slots=True, repr=False)
class Scene:
    space: str
    doc: Cut
    target: Target
    assets: dict[str, StudioAsset]
    adapter: adapters.Adapter | None
    plan: Json

    def restore(self, root: Path, spec: Direction, *, validate: bool = False, copy_only: bool = False) -> Material:
        files = {}
        media = None
        for k, item in self.assets.items():
            main = k == self.target.source
            if spec.action == "ideas" or (copy_only and not main):
                continue
            path = root / k
            storage.restore(self.space, item.files[self.variant(k)], path)
            files[k] = path
            if main:
                media = Footage(self.target, path, item.kind == "video")
        material = Material(files, media)
        if spec.action == "edit" and not copy_only:
            provider = self.plan["provider"]
            parts = image_parts(material.clip(), spec, provider)
            if list(parts.target) != self.plan["size"]:
                raise StudioError("plan_changed", 409)
            refs = [InputImage(reference(files[k]), "image/png", f"reference-{i}.png") for i, k in enumerate(spec.reference_ids, 1)]
            caps = image_capabilities(ImageGenerationModel[provider], self.plan["model"])
            if not caps.accepts_inputs({}, [parts.base, *refs]):
                raise StudioError("invalid_reference")
            material.parts, material.refs, material.selected = parts, refs, parts.selected_pixels
        elif spec.action == "motion" and not copy_only:
            material.video = video_spec(material.clip(), spec, files)
            if spec.mode == "mask":
                material.selected = check_mask(spec, self.target.size)
        if validate and spec.text_id:
            # Text never goes to the image vendor. Fail on missing glyphs or overflow before charging.
            for i in range(len(spec.variants)):
                board = variant_board(self.doc.board, spec, i)
                board.layers = [layer for layer in board.layers if layer.id == spec.text_id]
                paint(board, {}, root / "check.png")
        return material

    def variant(self, key: str) -> str:
        return "proxy" if key == self.target.source and self.target.track == "v1" and self.plan["action"] != "layout" else "original"


async def scene(db: AsyncSession, actor: Actor, pid: str, spec: Direction, match: str, *, current: bool = True) -> Scene:
    actor.require(spec.action == "ideas")
    revision = await actor.revision(db, pid, spec.revision_id)
    etag_match(revision, match)
    if current and (await actor.branch(db, pid, revision.branch_id)).head != revision.number:
        raise StudioError("revision_changed", 412)
    doc = Cut.model_validate(revision.document)
    target, ids = bind(doc, spec)
    items = await actor.assets(db, pid, ids)
    if any(items[k].kind != "image" for k in spec.input_ids()):
        raise StudioError("invalid_reference")
    if sum(a.size for a in items.values()) > 384 * 1024**2:
        raise StudioError("media_too_large", 413)
    if spec.action == "motion" and (spec.frames < 2 or (spec.use_last and (not target.source or items[target.source].kind != "video" or spec.frame == spec.end - 1))):
        raise StudioError("frame_range")
    if spec.model_id and not await hold_registration(db, spec.model_id):
        raise StudioError("model_unavailable", 404)
    adapter = await adapters.configure(db, actor, spec)
    cfg = adapter.config if adapter else {}
    size = target.size
    if spec.action == "edit" and target.source:
        if target.track == "board":
            properties = items[target.source].properties
            size = (properties["width"], properties["height"])
        try:
            size = edit_pixels._size(size, cfg["llm_factory"], spec.mode == "mask")
            for i in range(spec.calls):
                edit_pixels.instructions(spec.task(i))
        except PixelError as exc:
            raise StudioError(str(exc)) from None
    cost = await asyncio.to_thread(adapters.price_offer, spec, adapter, size)
    plan: Json = {
        "adapter": ADAPTER,
        "action": spec.action,
        "route": adapters.route_for(spec),
        "track": target.track,
        "source_id": target.source,
        "start": target.start + spec.start,
        "branch_id": revision.branch_id,
        "number": revision.number,
        "direction": spec.persist(),
        "provider": cfg.get("llm_factory"),
        "instance": cfg.get("instance_name"),
        "model": cfg.get("llm_name"),
        "size": list(size),
        "seconds": spec.seconds,
        "cost": cost,
        "registration": adapter.registration if adapter else None,
        "rates": digest(repr(adapter.price)) if adapter else None,
    }
    if current and spec.skill:
        plan["skill"] = await studio_skills.stamp(db, actor, spec, plan, cfg)
    result = Scene(storage.bucket(actor.tenant_id, actor.owner_id), doc, target, items, adapter, plan)
    plan["materials"] = digest({k: a.files[result.variant(k)]["sha256"] for k, a in items.items()})
    return result


async def check_tool(db: AsyncSession, actor: Actor, pid: str, probe: ToolCheck, match: str) -> Json:
    """Resolve the actual placement, dimensions, route and price without even restoring a file.

    Only a subsequent quote can validate actual pixels and wording or create an approval proof.
    """
    studio_skills.require(actor)
    frames = probe.end - probe.start
    if not 1 <= frames <= MAX_SECONDS * FPS or (probe.tool in ("choreo/1", "animate/1") and frames < 2):
        raise StudioError("frame_range")
    spec = Direction(
        revision_id=probe.revision_id,
        target_id=probe.target_id,
        model_id=probe.model_id,
        start=probe.start,
        end=probe.end,
        frame=probe.start,
        action=guided_action(probe.tool),
        variants=[Variant(prompt="preview")],
    )
    result = await scene(db, actor, pid, spec, match)
    if probe.tool == "choreo/1" and result.target.track != "v1":
        raise StudioError("frame_range")
    return {**probe.model_dump(), **{k: result.plan[k] for k in ("provider", "model", "instance", "route", "size", "seconds", "cost")}}


async def precheck(item: Scene, spec: Direction) -> int | None:
    def check() -> int | None:
        with TemporaryDirectory(prefix="studio-preflight-") as root:
            return item.restore(Path(root), spec, validate=True).selected

    async with _capacity:
        return await finish_owned_work(asyncio.to_thread(check))


async def extract(db: AsyncSession, actor: Actor, pid: str, rid: str, tid: str, frame: int) -> bytes:
    doc = Cut.model_validate((await actor.revision(db, pid, rid)).document)
    target = locate(doc, tid, read_only=True)
    if not target.source or not 0 <= frame < target.length:
        raise StudioError("frame_range")
    asset = (await actor.assets(db, pid, {target.source}))[target.source]
    await db.commit()

    def still() -> bytes:
        with TemporaryDirectory(prefix="studio-still-") as root:
            path = Path(root) / "original"
            variant = "original" if target.track == "board" else "proxy"
            storage.restore(storage.bucket(actor.tenant_id, actor.owner_id), asset.files[variant], path)
            return Footage(target, path, asset.kind == "video").still(frame)

    async with _capacity:
        return await finish_owned_work(asyncio.to_thread(still))
