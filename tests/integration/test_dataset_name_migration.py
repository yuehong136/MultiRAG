"""PostgreSQL upgrades retain all knowledge bases and enforce active tenant names."""

from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from tests.support.database import _alembic_config, scratch_database

pytestmark = pytest.mark.integration

_PARENT = "6d62c380f9bf"
_REVISION = "7b4012ed637a"
_DEFINITION = sa.text("SELECT indexdef FROM pg_indexes WHERE schemaname = 'usr_ai' AND indexname = 'idx_kb_tenant_name_ci'")
_ROWS = sa.text("SELECT id, name, status FROM usr_ai.t_ai_knowledgebases ORDER BY id")


def _cfg(db: sa.Connection) -> Config:
    cfg = _alembic_config()
    cfg.attributes["connection"] = db
    return cfg


@pytest.fixture
def previous(tmp_path: Path, postgres_service: None) -> Iterator[sa.Engine]:
    with scratch_database(tmp_path, bootstrap=False) as engine:
        with engine.begin() as db:
            db.execute(sa.schema.CreateSchema("usr_ai"))
            db.exec_driver_sql("CREATE TABLE usr_ai.t_ai_knowledgebases (id int PRIMARY KEY, tenant_id varchar(32), name varchar(128), status varchar(1))")
            db.exec_driver_sql("INSERT INTO usr_ai.t_ai_knowledgebases VALUES (1,'a','Sales','1'), (2,'b','sales','1'), (3,'a','SALES','0')")
            command.stamp(_cfg(db), _PARENT)
        yield engine


def test_dataset_name_upgrade_and_fresh_install_match(previous: sa.Engine, bootstrapped_engine: sa.Engine) -> None:
    with bootstrapped_engine.connect() as fresh:
        expected = fresh.scalar(_DEFINITION)
        assert expected is not None
    with previous.begin() as db:
        command.upgrade(_cfg(db), _REVISION)
    with previous.connect() as db:
        assert db.scalar(_DEFINITION) == expected
    with pytest.raises(sa.exc.IntegrityError), previous.begin() as db:
        db.exec_driver_sql("UPDATE usr_ai.t_ai_knowledgebases SET status='1' WHERE id=3")
    with previous.begin() as db:
        # An existing correct index is also possible after a metadata bootstrap.
        command.stamp(_cfg(db), _PARENT)
        command.upgrade(_cfg(db), _REVISION)
        command.downgrade(_cfg(db), _PARENT)
    with previous.connect() as db:
        assert db.scalar(_DEFINITION) is None
        assert db.execute(_ROWS).all() == [(1, "Sales", "1"), (2, "sales", "1"), (3, "SALES", "0")]


def test_dataset_name_upgrade_fails_closed(previous: sa.Engine) -> None:
    with previous.begin() as db:
        db.exec_driver_sql("UPDATE usr_ai.t_ai_knowledgebases SET status='1' WHERE id=3")
        before = db.execute(_ROWS).all()
    with pytest.raises(RuntimeError, match="1 duplicate active dataset name"), previous.begin() as db:
        command.upgrade(_cfg(db), _REVISION)
    with previous.begin() as db:
        assert db.scalar(_DEFINITION) is None
        assert db.execute(_ROWS).all() == before
        db.exec_driver_sql("CREATE INDEX idx_kb_tenant_name_ci ON usr_ai.t_ai_knowledgebases (name)")
    with pytest.raises(RuntimeError, match="Incompatible index"), previous.begin() as db:
        command.upgrade(_cfg(db), _REVISION)
    with previous.connect() as db:
        assert db.scalar(sa.text("SELECT version_num FROM usr_ai.alembic_version")) == _PARENT
        assert db.execute(_ROWS).all() == before
