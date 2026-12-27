"""Canvas names are unique within a category, without rewriting old drafts."""

from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from tests.support.database import _alembic_config, scratch_database

pytestmark = pytest.mark.integration

_PARENT = "7b4012ed637a"
_REVISION = "03fce6b2d975"
_DEFINITION = sa.text("SELECT indexdef FROM pg_indexes WHERE schemaname = 'usr_ai' AND indexname = 'idx_user_canvas_user_category_title'")
_ROWS = sa.text("SELECT id, user_id, canvas_category, title FROM usr_ai.t_ai_user_canvases ORDER BY id")


def _cfg(db: sa.Connection) -> Config:
    cfg = _alembic_config()
    cfg.attributes["connection"] = db
    return cfg


@pytest.fixture
def previous(tmp_path: Path, postgres_service: None) -> Iterator[sa.Engine]:
    with scratch_database(tmp_path, bootstrap=False) as engine:
        with engine.begin() as db:
            db.execute(sa.schema.CreateSchema("usr_ai"))
            db.exec_driver_sql("CREATE TABLE usr_ai.t_ai_user_canvases (id int PRIMARY KEY, user_id varchar(255) NOT NULL, canvas_category varchar(32) NOT NULL, title varchar(255))")
            db.exec_driver_sql("""
                INSERT INTO usr_ai.t_ai_user_canvases VALUES
                    (1,'a','agent_canvas','FAQ'), (2,'b','agent_canvas','FAQ'),
                    (3,'a','dataflow_canvas','FAQ'), (4,'a','agent_canvas','Open'),
                    (5,'a','agent_canvas',NULL), (6,'a','agent_canvas',NULL)
            """)
            command.stamp(_cfg(db), _PARENT)
        yield engine


def test_canvas_title_upgrade_matches_fresh_install(previous: sa.Engine, bootstrapped_engine: sa.Engine) -> None:
    with bootstrapped_engine.connect() as fresh:
        expected = fresh.scalar(_DEFINITION)
        assert expected is not None
    with previous.begin() as db:
        before = db.execute(_ROWS).all()
        command.upgrade(_cfg(db), _REVISION)
    with previous.connect() as db:
        assert db.scalar(_DEFINITION) == expected
    for conflict in ("SET canvas_category='agent_canvas' WHERE id=3", "SET title='FAQ' WHERE id=4"):
        with pytest.raises(sa.exc.IntegrityError), previous.begin() as db:
            db.exec_driver_sql(f"UPDATE usr_ai.t_ai_user_canvases {conflict}")
    with previous.begin() as db:
        command.stamp(_cfg(db), _PARENT)
        command.upgrade(_cfg(db), _REVISION)
        command.downgrade(_cfg(db), _PARENT)
    with previous.connect() as db:
        assert db.scalar(_DEFINITION) is None
        assert db.execute(_ROWS).all() == before


def test_duplicate_scoped_titles_and_invalid_index_stop_upgrade(previous: sa.Engine) -> None:
    with previous.begin() as db:
        db.exec_driver_sql("UPDATE usr_ai.t_ai_user_canvases SET title='FAQ' WHERE id=4")
        before = db.execute(_ROWS).all()
    with pytest.raises(RuntimeError, match="1 duplicate canvas title") as error, previous.begin() as db:
        command.upgrade(_cfg(db), _REVISION)
    assert "FAQ" not in str(error.value)
    with previous.begin() as db:
        assert db.scalar(_DEFINITION) is None
        assert db.execute(_ROWS).all() == before
        db.exec_driver_sql("CREATE INDEX idx_user_canvas_user_category_title ON usr_ai.t_ai_user_canvases (user_id,canvas_category,title)")
    with pytest.raises(RuntimeError, match="Incompatible index"), previous.begin() as db:
        command.upgrade(_cfg(db), _REVISION)
    with previous.connect() as db:
        assert db.scalar(sa.text("SELECT version_num FROM usr_ai.alembic_version")) == _PARENT
        assert db.execute(_ROWS).all() == before
