"""Exercise both directions on a private database and refuse lossy rollback."""

from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from api.db.db_models import ImageLayoutTemplate
from tests.support.database import _alembic_config, scratch_database

pytestmark = pytest.mark.integration


def test_personal_templates_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _alembic_config()
    graph = ScriptDirectory.from_config(cfg)
    rev = graph.get_revision("57e06a3d12b9")
    assert rev and rev.down_revision == "9fc732adf816"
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
        table = ImageLayoutTemplate.__tablename__
        assert set(sa.inspect(db).get_table_names(schema="usr_ai")) == tables | {table}
        assert [index["name"] for index in sa.inspect(db).get_indexes(table, schema="usr_ai")] == ["ix_image_template_work"]
        command.downgrade(cfg, rev.down_revision)
        assert set(sa.inspect(db).get_table_names(schema="usr_ai")) == tables
        command.upgrade(cfg, rev.revision)
        meta = sa.MetaData(schema="usr_ai")
        tmpl = sa.Table(table, meta, autoload_with=db)
        draft = sa.Table("t_ai_image_layout_draft", meta, autoload_with=db)
        assert set(tmpl.c.keys()) == set(ImageLayoutTemplate.__table__.c.keys())
        w, v, d = (uuid4().hex for _ in range(3))
        scope = {"tenant_id": uuid4().hex, "owner_id": uuid4().hex}
        db.execute(meta.tables["usr_ai.t_ai_image_artwork"].insert().values(**scope, id=w, title="", revision=1, state="active", updated_at=sa.func.now()))
        db.execute(
            meta.tables["usr_ai.t_ai_image_version"]
            .insert()
            .values(**scope, id=v, artwork_id=w, operation="generate", state="active", batch_id=uuid4().hex, output_index=0, output={}, created_at=sa.func.now())
        )
        db.execute(tmpl.insert().values(**scope, id=uuid4().hex, artwork_id=w, base_version_id=v, source_draft_id=d, source_revision=1, name="one", created_at=sa.func.now(), content={}))
        with pytest.raises(RuntimeError, match="templates exist"):
            rev.module.downgrade()
        assert db.scalar(sa.select(sa.func.count()).select_from(tmpl)) == 1
        db.execute(tmpl.delete())
        db.execute(draft.insert().values(**scope, id=d, artwork_id=w, base_version_id=v, revision=1, content={"template": {"id": "retained"}}, offer={}, candidate={}, updated_at=sa.func.now()))
        with pytest.raises(RuntimeError, match="template drafts exist"):
            rev.module.downgrade()
