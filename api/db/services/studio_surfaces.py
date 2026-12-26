"""Pictures worn by a figure are frozen with the approved take and put on its registered model for that run only."""

import asyncio
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy.ext.asyncio import AsyncSession

from agent.sandbox.production import policy
from agent.sandbox.production.dress import Cloth, dress, sheets
from api.db.db_models import StudioJob
from api.db.services.studio_store import Actor, Json
from api.media import studio_storage as storage
from api.media.studio_blocking import Performance
from api.media.studio_protocol import StudioError
from api.media.studio_surfaces import cloth
from common.asyncio_utils import finish_owned_work


@lru_cache(maxsize=32)
def _sheets(root: Path, asset: str) -> dict[str, tuple[int, int]]:
    # The name is the digest of the content, so an entry can never go stale.
    return sheets(policy.asset_file(root, asset).read_bytes())


async def parts(root: Path, asset: str) -> dict[str, tuple[int, int]]:
    try:
        return await asyncio.to_thread(_sheets, root, asset)
    except (OSError, ValueError, KeyError):
        raise StudioError("performance_asset_changed", 409) from None


async def _pictures(db: AsyncSession, owner: Actor, pid: str, source: Performance) -> dict[str, Json]:
    rows = await owner.assets(db, pid, source.look.pictures())
    if any(row.kind != "image" for row in rows.values()):
        raise StudioError("invalid_source")
    return {key: row.files["proxy"] for key, row in rows.items()}


async def freeze(db: AsyncSession, owner: Actor, pid: str, root: Path, asset: str, source: Performance) -> Json:
    """What a reservation keeps: the digest of each picture as the director saw it."""
    if not source.look.surfaces:
        return {}
    if {item.part for item in source.look.surfaces} - (await parts(root, asset)).keys():
        raise StudioError("performance_surface", 409)
    return {"surfaces": {key: file["sha256"] for key, file in (await _pictures(db, owner, pid, source)).items()}}


async def approved(db: AsyncSession, owner: Actor, job: StudioJob, source: Performance) -> dict[str, Json]:
    if not source.look.surfaces:
        return {}
    files = await _pictures(db, owner, job.project_id, source)
    if {key: file["sha256"] for key, file in files.items()} != job.payload.get("surfaces"):
        raise StudioError("performance_changed", 409)
    return files


async def fit(root: Path, space: str, asset: str, source: Performance, files: dict[str, Json]) -> bytes | None:
    if not files:
        return None
    sizes = await parts(root, asset)
    if {item.part for item in source.look.surfaces} - sizes.keys():
        raise StudioError("performance_surface", 409)

    def work() -> bytes:
        clothes = []
        with TemporaryDirectory(prefix="studio-surface-") as folder:
            for item in source.look.surfaces:
                path = Path(folder) / item.image
                if not path.exists():
                    storage.restore(space, files[item.image], path)
                clothes.append(Cloth(item.part, cloth(path, sizes[item.part]), item.metallic, item.roughness))
        return dress(policy.asset_file(root, asset).read_bytes(), clothes)

    try:
        return await finish_owned_work(asyncio.to_thread(work))
    except (OSError, ValueError):
        raise StudioError("performance_asset_changed", 409) from None
