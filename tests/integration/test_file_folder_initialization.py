"""Initial root listings race on separate connections and converge on the same folders."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from api.apps.services.file_api_service import list_files
from api.db.db_models import File
from api.db.services.file_service import FileService


def test_concurrent_root_and_legacy_duplicates(bootstrapped_engine: sa.Engine) -> None:
    tenant, other = uuid4().hex, uuid4().hex
    barrier = Barrier(4)

    def first_open(_: int) -> dict[str, str]:
        with Session(bootstrapped_engine) as session:
            barrier.wait(timeout=10)
            success, listing = list_files(session, tenant, {})
            assert success and listing["total"] == 2
            return {item["name"]: item["id"] for item in listing["files"]}

    with ThreadPoolExecutor(max_workers=4) as workers:
        listings = list(workers.map(first_open, range(4)))
    folders = listings[0]
    assert set(folders) == {"skills", ".knowledgebase"} and all(row == folders for row in listings)
    with Session(bootstrapped_engine) as session:
        root = session.scalars(sa.select(File.id).where(File.tenant_id == tenant, File.id == File.parent_id)).one()
        children = {}
        duplicates = []

        def add(name: str, parent: str, *, owner: str = tenant, kind: str = "folder", location: str = "") -> str:
            identity = uuid4().hex
            session.add(File(id=identity, parent_id=parent, name=name, created_by=owner, tenant_id=owner, type=kind, location=location, create_time=9000000000000))
            return identity

        for name in folders:
            duplicate = add(name, root)
            duplicates.append(duplicate)
            children[name] = add("child", duplicate)
        same_name = add("skills", root, kind="doc")
        foreign = add("skills", root, owner=other)
        foreign_child = add("nested", folders["skills"], owner=other)
        recovery = add("skills", root)
        object_id = add("local.txt", recovery, kind="doc", location="local.txt")
        session.commit()
    with Session(bootstrapped_engine) as session:
        success, listing = list_files(session, tenant, {})
        assert success and listing["total"] == 4
        assert len({item["id"] for item in listing["files"]}) == 4
        assert list_files(session, other, {"parent_id": root})[0] is False
        with pytest.raises(PermissionError):
            FileService.new_a_file_from_kb(session, other, "foreign", root)
    with Session(bootstrapped_engine) as reader:
        assert not reader.scalars(sa.select(File).where(File.id.in_(duplicates))).all()
        for name, child in children.items():
            assert reader.get(File, child).parent_id == folders[name]
        assert reader.get(File, same_name).type == "doc"
        assert reader.get(File, foreign).parent_id == root
        assert reader.get(File, foreign_child).parent_id == folders["skills"]
        assert reader.get(File, recovery).name != "skills"
        assert reader.get(File, object_id).parent_id == recovery
