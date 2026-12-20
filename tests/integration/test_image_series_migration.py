"""Verify a repeatable, forward-only when populated, additive change against real PostgreSQL."""

from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from api.db.db_models import ImageProjectAsset, ImageSeries, ImageSeriesRun
from tests.support.database import _alembic_config, scratch_database

pytestmark = pytest.mark.integration


def test_image_series_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _alembic_config()
    rev = ScriptDirectory.from_config(cfg).get_revision("6d33b125a704")
    assert rev and rev.down_revision == "57e06a3d12b9"
    with scratch_database(tmp_path, bootstrap=False) as isolated, isolated.begin() as db:
        cfg.attributes["connection"] = db
        db.execute(sa.schema.CreateSchema("usr_ai"))
        db.execute(sa.text("CREATE TABLE usr_ai.t_ai_knowledgebases (id varchar(32) PRIMARY KEY)"))
        command.stamp(cfg, "fa7298cbe416")
        command.upgrade(cfg, rev.down_revision)
        tables = set(sa.inspect(db).get_table_names(schema="usr_ai"))
        command.upgrade(cfg, rev.revision)
        command.upgrade(cfg, rev.revision)
        monkeypatch.setattr(rev.module, "op", Operations(MigrationContext.configure(db)))
        rev.module.upgrade()
        models = [ImageSeries, ImageSeriesRun, ImageProjectAsset]
        assert set(sa.inspect(db).get_table_names(schema="usr_ai")) == tables | {model.__tablename__ for model in models}
        for model in models:
            inspector = sa.inspect(db)
            cols = inspector.get_columns(model.__tablename__, schema="usr_ai")
            assert {col["name"]: col["nullable"] for col in cols} == {col.name: col.nullable for col in model.__table__.c}
            indexes = inspector.get_indexes(model.__tablename__, schema="usr_ai")
            assert {i["name"]: i["column_names"] for i in indexes if not i.get("duplicates_constraint")} == {i.name: list(i.columns.keys()) for i in model.__table__.indexes}
        command.downgrade(cfg, rev.down_revision)
        assert set(sa.inspect(db).get_table_names(schema="usr_ai")) == tables
        command.upgrade(cfg, rev.revision)
        w, v, t, s = (uuid4().hex for _ in range(4))
        scope = {"tenant_id": uuid4().hex, "owner_id": uuid4().hex}
        db.execute(sa.text("INSERT INTO usr_ai.t_ai_image_artwork (id,title,revision,state,updated_at,tenant_id,owner_id) VALUES (:w,'',1,'active',now(),:tenant_id,:owner_id)"), {**scope, "w": w})
        db.execute(
            sa.text(
                "INSERT INTO usr_ai.t_ai_image_version (id,artwork_id,operation,state,batch_id,output_index,output,created_at,tenant_id,owner_id) VALUES (:v,:w,'generate','active',:b,0,'{}',now(),:tenant_id,:owner_id)"
            ),
            {**scope, "w": w, "v": v, "b": uuid4().hex},
        )
        db.execute(
            sa.text(
                "INSERT INTO usr_ai.t_ai_image_layout_template (id,artwork_id,base_version_id,source_draft_id,source_revision,name,created_at,content,tenant_id,owner_id) VALUES (:t,:w,:v,:d,1,'name',now(),'{}',:tenant_id,:owner_id)"
            ),
            {**scope, "w": w, "v": v, "d": uuid4().hex, "t": t},
        )
        db.execute(ImageProjectAsset.__table__.insert().values(**scope, artwork_id=w, version_id=v, role="style", digest="a" * 64, created_at=sa.func.now()))
        with pytest.raises(RuntimeError, match="project assets exist"):
            rev.module.downgrade()
        db.execute(ImageProjectAsset.__table__.delete())
        db.execute(ImageSeries.__table__.insert().values(**scope, id=s, artwork_id=w, template_id=t, content={}, updated_at=sa.func.now()))
        with pytest.raises(RuntimeError, match="Image series"):
            rev.module.downgrade()
        db.execute(ImageSeriesRun.__table__.insert().values(**scope, series_id=s, revision=1, plan_digest="0" * 64, state="queued", items=[], created_at=sa.func.now()))
        with pytest.raises(RuntimeError, match="Image series"):
            rev.module.downgrade()
        assert db.scalar(sa.select(sa.func.count()).select_from(ImageSeriesRun)) == 1
