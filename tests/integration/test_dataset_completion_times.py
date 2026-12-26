"""The original knowledgebase upgrade must agree with fresh installs about completion times."""

from datetime import datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command

from api.db.db_models import Knowledgebase
from tests.support.database import _alembic_config, scratch_database

pytestmark = pytest.mark.integration


def test_dataset_completion_times_survive_upgrade_and_readback(tmp_path: Path) -> None:
    columns = ("raptor_task_finish_at", "mindmap_task_finish_at")
    finished = (datetime(2026, 1, 31, 23, 59, 59, 123456), datetime(2026, 2, 1, 0, 0, 1))
    with scratch_database(tmp_path, bootstrap=False) as engine:
        with engine.begin() as db:
            db.exec_driver_sql("CREATE SCHEMA usr_ai")
            db.exec_driver_sql("CREATE TABLE usr_ai.t_ai_knowledgebases (id varchar(32) PRIMARY KEY)")
            db.exec_driver_sql("CREATE TABLE usr_ai.t_ai_documents (id varchar(32) PRIMARY KEY)")
            db.exec_driver_sql("INSERT INTO usr_ai.t_ai_knowledgebases VALUES ('pending'), ('complete')")
            cfg = _alembic_config()
            cfg.attributes["connection"] = db
            command.stamp(cfg, "efce62e1c3ac")
            command.upgrade(cfg, "24df210f5ebf")
        kb = Knowledgebase.__table__
        with engine.begin() as writer:
            upgraded = {item["name"]: item for item in sa.inspect(writer).get_columns(kb.name, schema="usr_ai")}
            for name in columns:
                assert upgraded[name]["nullable"] and kb.c[name].nullable
                for data_type in (upgraded[name]["type"], kb.c[name].type):
                    assert isinstance(data_type, sa.DateTime)
                    assert not data_type.timezone
            writer.execute(
                sa.text("UPDATE usr_ai.t_ai_knowledgebases SET raptor_task_finish_at=:raptor, mindmap_task_finish_at=:mindmap WHERE id='complete'"), {"raptor": finished[0], "mindmap": finished[1]}
            )
        with engine.connect() as reader:
            rows = reader.execute(sa.select(kb.c.id, *(kb.c[name] for name in columns)).order_by(kb.c.id)).all()
            assert rows == [("complete", *finished), ("pending", None, None)]
