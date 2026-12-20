"""Database schema bootstrap orchestration for API process startup.

Fresh databases are created from the current ORM metadata and then stamped at
the Alembic head.  Existing databases must take the opposite order: migrations
first, model-first creation second.  Otherwise a newly added table can refer to
constraints that only a pending migration installs on an existing parent.
"""

import argparse
from pathlib import Path

from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect as sa_inspect

from api.db.db_models import Base, engine, init_database_tables, upgrade_database_tables

_SCHEMA = "usr_ai"


def bootstrap_database_schema(*, migrate: bool = False) -> None:
    """Check readiness without DDL unless this process owns the migration."""
    if not migrate:
        scripts = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "configs" / "alembic"))
        expected = scripts.get_current_head()
        with engine.connect() as connection:
            context = MigrationContext.configure(connection, opts={"version_table_schema": _SCHEMA})
            heads = context.get_current_heads()
            if not expected or heads != (expected,):
                raise RuntimeError("Database schema is not at the current revision. Run with --migrate before starting services.")
            required = {table.name for table in Base.metadata.tables.values() if table.schema == _SCHEMA}
            missing = required.difference(sa_inspect(connection).get_table_names(schema=_SCHEMA))
            if missing:
                raise RuntimeError(f"Missing database tables: {', '.join(sorted(missing))}. Run with --migrate before starting services.")
        return

    is_fresh_install = not sa_inspect(engine).get_table_names(schema=_SCHEMA)
    if is_fresh_install:
        init_database_tables()
        upgrade_database_tables(is_fresh_install=True)
        return

    # Stored schemas may be missing parent constraints required by tables in
    # current ORM metadata.  Run the authoritative migration chain before any
    # model-first creation attempts to reference those parents.
    upgrade_database_tables(is_fresh_install=False)
    init_database_tables()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False, description="Check the MultiRAG database schema.")
    parser.add_argument("--migrate", action="store_true", help="Create or upgrade the schema before starting consumers.")
    bootstrap_database_schema(migrate=parser.parse_args().migrate)
