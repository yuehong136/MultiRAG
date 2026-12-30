"""Scratch database primitives shared by fixture families."""

import gc
import json
import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import sqlalchemy as sa

from common.config_utils import CONFIGS
from tests.support.resource_journal import ResourceJournal

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _alembic_config() -> Any:
    """cwd 无关的 alembic 配置（script_location 锚定仓库根）。"""
    from alembic.config import Config

    cfg = Config(str(_REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(_REPO_ROOT / "configs" / "alembic"))
    return cfg


# EIM-ADR-29 point 5 adds a Provider Account column and a binding method to
# tables the I21 and I6 migrations validate exactly.
ENTERPRISE_WEB_LOGIN_REVISION = "c7e9b1d3f5a7"
_BEFORE_ENTERPRISE_WEB_LOGIN = "b4d6f8a0c2e4"


def rewind_enterprise_web_login(cfg: Any) -> None:
    """Give a model-first scratch DB the identity tables older revisions validate.

    The DB is stamped at the web-login revision and taken back with that
    revision's own downgrade; the caller then stamps the revision it tests.
    ``cfg`` carries the open connection in ``attributes["connection"]``.
    """
    from alembic import command

    command.stamp(cfg, ENTERPRISE_WEB_LOGIN_REVISION)
    command.downgrade(cfg, _BEFORE_ENTERPRISE_WEB_LOGIN)


def _pg_url(dbname: str) -> sa.engine.URL:
    pg = CONFIGS["postgresql"]
    return sa.engine.URL.create(
        "postgresql+psycopg",
        username=pg["user"],
        password=str(pg["password"]),
        host=pg["host"],
        port=int(pg["port"]),
        database=dbname,
    )


def _pg_role_can_create_db(url: sa.engine.URL) -> bool:
    """只读探测：配置的 PG 角色是否有 CREATEDB/superuser 权限。"""
    engine = sa.create_engine(url)
    try:
        with engine.connect() as conn:
            return bool(conn.execute(sa.text("SELECT rolcreatedb OR rolsuper FROM pg_roles WHERE rolname = current_user")).scalar())
    except Exception:
        return False
    finally:
        engine.dispose()


@contextmanager
def light_process() -> Iterator[None]:
    """Leave what earlier tests have left behind out of every garbage collection.

    A full collection stops all threads. After a thousand tests in one process it
    takes longer than the five seconds that a transaction of a Run may rest, and
    PostgreSQL then ends the transaction. A real host has no such past.
    """
    gc.freeze()
    try:
        yield
    finally:
        gc.unfreeze()


# One prepared database per server and set of models, while database_templates() is active.
_templates: dict[tuple[str, frozenset[str]], tuple[str, ResourceJournal]] | None = None


def _bootstrap(name: str) -> None:
    """Create the model tables and stamp the head revision, like a fresh installation."""
    from alembic import command

    from api.db.db_models import Base

    engine = sa.create_engine(_pg_url(name), poolclass=sa.NullPool)
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE SCHEMA usr_ai"))
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        cfg = _alembic_config()
        cfg.attributes["connection"] = connection
        command.stamp(cfg, "head")


def _drop_database(admin: sa.Engine, name: str) -> None:
    with admin.connect() as connection:
        connection.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        assert connection.scalar(sa.text("SELECT count(*) FROM pg_database WHERE datname=:name"), {"name": name}) == 0


def _drop_template(name: str, journal: ResourceJournal) -> None:
    _drop_database(sa.create_engine(_pg_url(CONFIGS["postgresql"]["dbname"]), isolation_level="AUTOCOMMIT", poolclass=sa.NullPool), name)
    journal.event("database-cleanup-readback", database=name, absent=True)


def _template(admin: sa.Engine) -> str | None:
    if _templates is None:
        return None
    from api.db.db_models import Base

    # A test may register further models; they must not be missing from its database.
    key = (admin.url.render_as_string(hide_password=True), frozenset(Base.metadata.tables))
    if key not in _templates:
        name = f"multirag_test_template_{uuid4().hex[:12]}"
        journal = ResourceJournal("database_template")
        journal.event("reserve-database", database=name, host=admin.url.host, port=admin.url.port, role=admin.url.username)
        with admin.connect() as connection:
            connection.execute(sa.text(f'CREATE DATABASE "{name}"'))
        try:
            _bootstrap(name)
            with admin.connect() as connection:
                # PostgreSQL refuses to copy a database that somebody is connected to.
                connection.execute(sa.text(f'ALTER DATABASE "{name}" ALLOW_CONNECTIONS false'))
        except BaseException:
            _drop_database(admin, name)
            raise
        _templates[key] = name, journal
    return _templates[key][0]


def create_model_database(admin: sa.Engine, name: str) -> None:
    """Create a database with the tables of the models, stamped at the head revision."""
    template = _template(admin)
    with admin.connect() as connection:
        connection.execute(sa.text(f'CREATE DATABASE "{name}"' + (f' TEMPLATE "{template}"' if template else "")))
    if template is None:
        _bootstrap(name)


@contextmanager
def database_templates() -> Iterator[None]:
    """Create model databases inside this block as copies of one that is built once.

    Building the tables takes seconds and most tests need a database of their own.
    """
    global _templates
    assert _templates is None, "Database templates are active already"
    _templates = {}
    try:
        yield
    finally:
        created, _templates = list(_templates.values()), None
        with ExitStack() as cleanup:  # One failure must not leave the others behind.
            for name, journal in created:
                cleanup.callback(_drop_template, name, journal)


@contextmanager
def scratch_database(evidence: Path, *, bootstrap: bool = True) -> Iterator[sa.Engine]:
    """Optionally bootstrap and always drop the exact owned DB."""
    evidence.mkdir(parents=True, exist_ok=True, mode=0o700)
    journal = ResourceJournal("scratch_database")
    name = f"multirag_test_{uuid4().hex[:12]}"
    manifest = {"database": name, "pid": os.getpid(), "created": False, "absent": False, "private_config": None, "containers": []}
    path = evidence / f"{name}.database.json"

    def save() -> None:
        journal.event("database-state", **manifest)
        path.write_text(json.dumps(manifest, indent=2))
        path.chmod(0o600)

    admin_url = _pg_url(CONFIGS["postgresql"]["dbname"])
    journal.event(
        "reserve-database",
        database=name,
        manifest=str(path),
        host=admin_url.host,
        port=admin_url.port,
        role=admin_url.username,
        borrowed_database=admin_url.database,
        borrowed="configured PostgreSQL service; never delete service",
    )
    assert _pg_role_can_create_db(admin_url), "HTTP verification requires isolated scratch database creation"
    with ExitStack() as cleanup:
        cleanup.callback(save)
        admin = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
        cleanup.callback(admin.dispose)

        def drop() -> None:
            with admin.connect() as connection:
                connection.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            with admin.connect() as connection:
                assert connection.scalar(sa.text("SELECT count(*) FROM pg_database WHERE datname=:name"), {"name": name}) == 0
                identity = connection.execute(sa.text("SELECT current_database(), current_user, inet_server_addr()::text, inet_server_port()")).one()
                journal.event("database-cleanup-readback", database=name, absent=True, admin_database=identity[0], role=identity[1], address=identity[2], port=identity[3])
            manifest["absent"] = True

        cleanup.callback(drop)
        save()
        with admin.connect() as connection:
            identity = connection.execute(sa.text("SELECT current_database(), current_user, inet_server_addr()::text, inet_server_port()")).one()
            journal.event("database-endpoint", database=name, admin_database=identity[0], role=identity[1], address=identity[2], port=identity[3])
            if not bootstrap:
                connection.execute(sa.text(f'CREATE DATABASE "{name}"'))
        if bootstrap:
            create_model_database(admin, name)
        manifest["created"] = True
        save()
        engine = sa.create_engine(_pg_url(name))
        cleanup.callback(engine.dispose)
        with engine.connect() as reader:
            identity = reader.execute(sa.text("SELECT current_database(), current_user, inet_server_addr()::text, inet_server_port()")).one()
            assert identity[0] == name
            journal.event("database-created-readback", database=identity[0], role=identity[1], address=identity[2], port=identity[3])
        yield engine


@pytest.fixture
def bootstrapped_engine(postgres_service: None, tmp_path: Path) -> Iterator[sa.Engine]:
    evidence = Path(os.environ.get("MULTIRAG_G_EVIDENCE_DIR", str(tmp_path)))
    with scratch_database(evidence) as engine:
        yield engine
