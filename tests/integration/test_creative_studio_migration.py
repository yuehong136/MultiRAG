"""Exercise repeat install, blank downgrade and protection with an actual private project."""

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from api.db.db_models import StudioAsset, StudioBranch, StudioJob, StudioProject, StudioRevision
from tests.support.database import _alembic_config, scratch_database

pytestmark = pytest.mark.integration


def test_studio_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _alembic_config()
    rev = ScriptDirectory.from_config(cfg).get_revision("8ca1f0d2b619")
    assert rev and rev.down_revision == "6d33b125a704"
    with scratch_database(tmp_path, bootstrap=False) as isolated, isolated.begin() as db:
        cfg.attributes["connection"] = db
        db.execute(sa.schema.CreateSchema("usr_ai"))
        command.stamp(cfg, rev.down_revision)
        before = set(sa.inspect(db).get_table_names(schema="usr_ai"))
        command.upgrade(cfg, rev.revision)
        command.upgrade(cfg, rev.revision)
        monkeypatch.setattr(rev.module, "op", Operations(MigrationContext.configure(db)))
        rev.module.upgrade()
        models = [StudioProject, StudioBranch, StudioRevision, StudioAsset, StudioJob]
        inspector = sa.inspect(db)
        assert set(inspector.get_table_names(schema="usr_ai")) == before | {model.__tablename__ for model in models}
        for model in models:
            name = model.__tablename__
            cols = inspector.get_columns(name, schema="usr_ai")
            assert {col["name"]: col["nullable"] for col in cols} == {col.name: col.nullable for col in model.__table__.c}
            indexes = inspector.get_indexes(name, schema="usr_ai")
            assert {i["name"]: i["column_names"] for i in indexes if not i.get("duplicates_constraint")} == {i.name: list(i.columns.keys()) for i in model.__table__.indexes}
            unique = inspector.get_unique_constraints(name, schema="usr_ai")
            assert {i["name"]: i["column_names"] for i in unique} == {u.name: list(u.columns.keys()) for u in model.__table__.constraints if isinstance(u, sa.UniqueConstraint)}
        command.downgrade(cfg, rev.down_revision)
        assert set(sa.inspect(db).get_table_names(schema="usr_ai")) == before
        command.upgrade(cfg, rev.revision)
        now = datetime.now(UTC)
        db.execute(sa.insert(StudioProject).values(tenant_id=uuid4().hex, owner_id=uuid4().hex, title="Private", created_at=now, updated_at=now, request_id=uuid4().hex, fingerprint="a" * 64))
        with pytest.raises(RuntimeError, match="Studio data exists"):
            command.downgrade(cfg, rev.down_revision)
        assert db.scalar(sa.select(sa.func.count()).select_from(StudioProject)) == 1
        assert len(sa.inspect(db).get_table_names(schema="usr_ai")) == len(before) + 5
