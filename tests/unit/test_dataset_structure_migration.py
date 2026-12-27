"""Run the deployed migration on both an empty and a populated schema."""

from pathlib import Path
from runpy import run_path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect

from api.db.db_models import Knowledgebase
from common.constants import STRUCTURE_TASKS


def test_upgrade_repeated_and_downgrade_preserve_user_rows() -> None:
    migration = run_path(str(Path(__file__).resolve().parents[2] / "configs/alembic/versions/dataset_structure_tasks.py"))
    engine = create_engine("sqlite://")
    table = Knowledgebase.__tablename__
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        conn.exec_driver_sql("attach database ':memory:' as usr_ai")
        migration["upgrade"]()
        conn.exec_driver_sql(f"create table usr_ai.{table}(id varchar(32), graph_task_id varchar(32))")
        conn.exec_driver_sql(f"insert into usr_ai.{table} values ('kept','prior')")
        migration["upgrade"]()
        migration["upgrade"]()

        def columns() -> set[str]:
            return {col["name"] for col in inspect(conn).get_columns(table, schema="usr_ai")}

        expected = {f"{job}_task_{key}" for job in STRUCTURE_TASKS for key in ["id", "finish_at"]}
        assert columns() == expected | {"id", "graph_task_id"}
        assert all(Knowledgebase.__table__.c[name].nullable for name in expected)
        assert tuple(conn.exec_driver_sql(f"select * from usr_ai.{table}").one()) == ("kept", "prior", *([None] * 12))
        migration["downgrade"]()
        assert columns() == {"id", "graph_task_id"}
        assert tuple(conn.exec_driver_sql(f"select * from usr_ai.{table}").one()) == ("kept", "prior")
