"""A damaged or stale queue entry must never change an unrelated installation."""

import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.db.db_models import SkillOperation, SkillVersion
from api.skills.package import validate_package
from api.skills.schemas import CreateSpace, UploadManifest
from api.skills.service import SkillService
from api.skills.storage import SkillStorage
from api.skills.worker import SkillWorker
from tests.integration.test_skill_assets import NoModels
from tests.integration.test_skill_assets import isolate_worker_queue as isolate_worker_queue
from tests.support.skill_objects import MemoryObjects


@pytest.mark.parametrize("scope", ["different_tenant", "other_space", "private", "active"])
async def test_queued_cleanup_cannot_mark_or_remove_other_assets(bootstrapped_async_engine: Any, scope: str) -> None:
    sessions = async_sessionmaker(bootstrapped_async_engine, expire_on_commit=False)
    tenant = uuid.uuid4().hex
    owner = uuid.uuid4().hex if scope == "different_tenant" else tenant
    storage = SkillStorage(MemoryObjects())
    search = NoModels()
    removed: list[str] = []

    async def cleanup(_: str, ids: list[str]) -> None:
        removed.extend(ids)

    worker = SkillWorker(sessions, storage, search, cleanup)
    async with sessions() as db:
        svc = SkillService(db, storage, search, session_owner=owner)
        space = await svc.create_space(owner, CreateSpace(name="Portrait " + owner, session_only=scope == "private"))
        pack = validate_package(UploadManifest(name="actor", version="1.0.0"), [("SKILL.md", b"---\nname: actor\ndescription: hand reference\n---\nMark occluded fingers.")])
        receipt = await svc.install(owner, space["id"], pack, True, "actor-install")
    assert await worker.run_once()
    vid = receipt["resource_id"]
    async with sessions() as db:
        svc = SkillService(db, storage, search)
        sid = space["id"] if scope in ("private", "active") else (await svc.create_space(tenant, CreateSpace(name="Other " + tenant)))["id"]
        version = await db.get_one(SkillVersion, vid)
        assert version.state == "installed" and version.index_state == "unindexed"
        body = {"space_id": sid, "resource_id": vid}
        job = svc.new_operation(tenant, "delete_version", "unrelated-removal", body, sid, vid)
        await db.commit()
    assert await worker.run_once()
    async with sessions() as db:
        finished = await db.get_one(SkillOperation, job.id)
        assert finished.state == "failed" and not removed
        assert (await db.get_one(SkillVersion, vid)).state == "installed"
        svc = SkillService(db, storage, search, session_owner=owner)
        assert (await svc.content(owner, space["id"], vid, "SKILL.md"))[0] == pack.files[0].data


async def test_failed_install_and_abandoned_upload_are_scoped(bootstrapped_async_engine: Any) -> None:
    sessions = async_sessionmaker(bootstrapped_async_engine, expire_on_commit=False)
    owner, other = uuid.uuid4().hex, uuid.uuid4().hex
    storage = SkillStorage(MemoryObjects())
    search = NoModels()
    worker = SkillWorker(sessions, storage, search, None)
    async with sessions() as db:
        svc = SkillService(db, storage, search)
        space = await svc.create_space(owner, CreateSpace(name="Preserve " + owner))
        pack = validate_package(UploadManifest(name="pose", version="1.0.0"), [("SKILL.md", b"---\nname: pose\ndescription: pose reference\n---\nStart.")])
        created = await svc.install(owner, space["id"], pack, False, "pose-install")
    assert await worker.run_once()
    vid = created["resource_id"]
    async with sessions() as db:
        svc = SkillService(db, storage, search)
        wrong = (await svc.create_space(other, CreateSpace(name="Other " + other)))["id"]
        job = svc.new_operation(other, "install", "obsolete", {"space_id": wrong, "version_id": vid, "skill_id": uuid.uuid4().hex}, wrong, vid)
        await db.commit()
    assert await worker.run_once()
    async with sessions() as db:
        assert (await db.get_one(SkillVersion, vid)).index_state == "unindexed"
        entry = await db.get_one(SkillOperation, job.id)
        assert entry.state == "failed"
        entry.phase = "staging"
        await db.commit()
    await worker.recover_staging()
    async with sessions() as db:
        entry = await db.get_one(SkillOperation, job.id)
        assert not entry.payload.get("cleanup_operation_id")
        assert (await db.get_one(SkillVersion, vid)).state == "installed"
