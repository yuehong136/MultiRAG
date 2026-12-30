"""Copies of the prepared database must equal one built from the models."""

from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from common.config_utils import CONFIGS
from tests.support import database
from tests.support.reflection import physical_database

pytestmark = pytest.mark.usefixtures("postgres_service")


def _contents(evidence: Path) -> dict[str, Any]:
    with database.scratch_database(evidence) as engine, engine.connect() as connection:
        tables = physical_database(connection)
        # The transaction that wrote a row differs between any two databases.
        return {name: {**table, "rows": [{key: value for key, value in row.items() if key != "_xmin"} for row in table["rows"]]} for name, table in tables.items()}


def _exists(name: str) -> bool:
    admin = sa.create_engine(database._pg_url(CONFIGS["postgresql"]["dbname"]), poolclass=sa.NullPool)
    with admin.connect() as connection:
        return bool(connection.scalar(sa.text("SELECT count(*) FROM pg_database WHERE datname=:name"), {"name": name}))


def test_a_copy_equals_a_database_built_from_the_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    copied = _contents(tmp_path / "copy")
    monkeypatch.setattr(database, "_templates", None)
    built = _contents(tmp_path / "built")
    assert len(built) > 100
    assert copied == built
    assert any(table["rows"] for name, table in built.items() if name.endswith("alembic_version"))


def test_copies_do_not_share_rows_and_the_template_is_dropped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(database, "_templates", None)
    with database.database_templates():
        with database.scratch_database(tmp_path / "first") as first, first.begin() as connection:
            connection.execute(sa.text("CREATE TABLE usr_ai.only_here (id int)"))
        with database.scratch_database(tmp_path / "second") as second:
            assert not sa.inspect(second).has_table("only_here", schema="usr_ai")
        assert database._templates is not None
        [(name, _)] = database._templates.values()
        assert _exists(name)
    assert not _exists(name)
