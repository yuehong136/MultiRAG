"""P6 appends planner and execution receipts; prior revisions remain untouched."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from api.db.db_models import StudioBranch, StudioMission, StudioProject, StudioRevision
from tests.support.database import _alembic_config, scratch_database

pytestmark = pytest.mark.integration


def test_mission_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _alembic_config()
    rev = ScriptDirectory.from_config(cfg).get_revision("b327cd6f8ea4")
    assert rev and rev.down_revision == "93f27af5d1bc"
    with scratch_database(tmp_path, bootstrap=False) as isolated, isolated.begin() as db:
        cfg.attributes["connection"] = db
        db.execute(sa.schema.CreateSchema("usr_ai"))
        command.stamp(cfg, "6d33b125a704")
        command.upgrade(cfg, rev.down_revision)
        now = datetime.now(UTC)
        record: dict[str, Any] = {"tenant_id": uuid4().hex, "owner_id": uuid4().hex, "created_at": now, "request_id": uuid4().hex, "fingerprint": "a" * 64}
        pid, bid, rid = (uuid4().hex for _ in range(3))
        db.execute(sa.insert(StudioProject).values(**record, id=pid, title="Original", updated_at=now))
        db.execute(sa.insert(StudioBranch).values(**record, id=bid, project_id=pid, title="First", updated_at=now, head=1))
        db.execute(sa.insert(StudioRevision).values(**record, id=rid, branch_id=bid, label="V1", number=1, document={}, impact={}))
        before = set(sa.inspect(db).get_table_names(schema="usr_ai"))
        command.upgrade(cfg, rev.revision)
        command.upgrade(cfg, rev.revision)
        monkeypatch.setattr(rev.module, "op", Operations(MigrationContext.configure(db)))
        rev.module.upgrade()
        inspector = sa.inspect(db)
        name = StudioMission.__tablename__
        table = StudioMission.__table__
        assert isinstance(table, sa.Table)
        assert set(inspector.get_table_names(schema="usr_ai")) == before | {name}
        cols = inspector.get_columns(name, schema="usr_ai")
        assert {col["name"]: col["nullable"] for col in cols} == {col.name: col.nullable for col in StudioMission.__table__.c}
        indexes = inspector.get_indexes(name, schema="usr_ai")
        assert {i["name"]: i["column_names"] for i in indexes if not i.get("duplicates_constraint")} == {i.name: list(i.columns.keys()) for i in table.indexes}
        unique = inspector.get_unique_constraints(name, schema="usr_ai")
        assert {i["name"]: i["column_names"] for i in unique} == {u.name: list(u.columns.keys()) for u in table.constraints if isinstance(u, sa.UniqueConstraint)}
        checks = inspector.get_check_constraints(name, schema="usr_ai")
        assert {i["name"] for i in checks} == {c.name for c in table.constraints if isinstance(c, sa.CheckConstraint)}
        links = inspector.get_foreign_keys(name, schema="usr_ai")
        assert {fk["referred_table"] for fk in links} == {"t_ai_studio_project", "t_ai_studio_revision"}
        assert db.scalar(sa.select(sa.func.count()).select_from(StudioMission)) == 0
        command.downgrade(cfg, rev.down_revision)
        assert set(sa.inspect(db).get_table_names(schema="usr_ai")) == before
        command.upgrade(cfg, rev.revision)
        db.execute(sa.insert(StudioMission).values(**record, project_id=pid, revision_id=rid, kind="plan", state="ready", epoch=0, scope={}, receipt={}, updated_at=now))
        with pytest.raises(RuntimeError, match="mission receipts exist"):
            command.downgrade(cfg, rev.down_revision)
        assert db.scalar(sa.select(StudioRevision.document)) == {}
        assert db.scalar(sa.select(StudioMission.revision_id)) == rid
