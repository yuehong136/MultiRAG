"""数据库引导路径与 alembic 迁移链结构的真库验证。

本仓库的建库语义（api/db/db_models.py）是双轨制：
- 全新环境：``init_database_tables()`` 按 db_models 建全部表 + stamp head
  （跳过历史迁移）；
- 存量环境：``alembic upgrade head``（历史迁移只含针对老库的列补丁，
  不自举空库——根迁移即 add_column）。

因此这里验证"fresh-install 引导 + 迁移链结构完整性"，而非空库全量上行。
"""

import logging
import runpy
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.db import UserAccountKind
from api.db.db_models import Base, User
from api.db.services.user_service import UserService
from tests.support.database import rewind_enterprise_web_login, scratch_database
from tests.support.resource_journal import ResourceJournal

_USER_ACCOUNT_REVISION = "7c8d9e0f1a2b"
_PRE_USER_ACCOUNT_REVISION = "e4f6a8b0c2d4"
_PRE_PROVIDER_REVISION = "a7c9e1f3b5d7"
_PROVIDER_REVISION = "b8d0f2a4c6e8"
_BEFORE_REPLACED_COLUMNS = "94ed7d91bd2c"
_NON_SECRET_PLACEHOLDER = "x"


@pytest.mark.parametrize("model_first", [False, True], ids=["stored-upgrade", "model-first"])
def test_file_commit_schema_upgrade_preserves_history(bootstrapped_engine: sa.Engine, alembic_cfg: Config, monkeypatch: pytest.MonkeyPatch, model_first: bool) -> None:
    """Both bootstrap paths enforce snapshot ordering and retain committed history."""
    from api.db.db_models import FileCommit, FileCommitItem

    revision = ScriptDirectory.from_config(alembic_cfg).get_revision("c9e1f3a5b7d9")
    assert revision is not None
    migration = revision.module
    schema = "file_commit_" + uuid.uuid4().hex[:12]
    journal = ResourceJournal("file_commit_schema")
    journal.event("reserve-schema", schema=schema, database=bootstrapped_engine.url.database)
    monkeypatch.setattr(migration, "SCHEMA", schema)
    with bootstrapped_engine.begin() as connection:
        connection.execute(sa.schema.CreateSchema(schema))
    try:
        with bootstrapped_engine.begin() as connection:
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            if model_first:
                metadata = sa.MetaData()
                for model in (FileCommit, FileCommitItem):
                    model.__table__.to_metadata(metadata, schema=schema, referred_schema_fn=lambda *_args: schema)
                metadata.create_all(connection)
            migration.upgrade()
            migration.upgrade()
            inspector = sa.inspect(connection)
            for model in (FileCommit, FileCommitItem):
                actual = {column["name"]: column for column in inspector.get_columns(model.__tablename__, schema=schema)}
                assert set(actual) == set(model.__table__.columns.keys())
                for column in model.__table__.columns:
                    assert actual[column.name]["type"].compile(dialect=connection.dialect) == column.type.compile(dialect=connection.dialect)
                    assert actual[column.name]["nullable"] == column.nullable
            commits, items = migration._tables()
            snapshot = {"file": {"name": "original", "hash": "a" * 64, "parent_id": "folder"}}
            connection.execute(commits.insert().values(id="commit", tenant_id="tenant", folder_id="folder", sequence=1, author_id="user", file_count=1, tree_state=snapshot))
            connection.execute(items.insert().values(id="item", commit_id="commit", file_id="file", operation="add", new_hash="a" * 64))
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(commits.insert().values(id="duplicate", tenant_id="tenant", folder_id="folder", sequence=1, author_id="user", file_count=0, tree_state={}))
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(items.insert().values(id="orphan", commit_id="missing", file_id="file", operation="add"))
            with pytest.raises(RuntimeError, match="persisted file commit history"):
                migration.downgrade()
        with bootstrapped_engine.connect() as reader:
            assert reader.scalar(sa.select(commits.c.tree_state).where(commits.c.id == "commit")) == snapshot
            assert reader.scalar(sa.select(sa.func.count()).select_from(items)) == 1
        with bootstrapped_engine.begin() as connection:
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            connection.execute(items.delete())
            connection.execute(commits.delete())
            migration.downgrade()
            assert not sa.inspect(connection).has_table(commits.name, schema=schema)
            assert not sa.inspect(connection).has_table(items.name, schema=schema)
            connection.execute(sa.text(f'CREATE TABLE "{schema}".t_ai_file_commits (id VARCHAR(32) PRIMARY KEY)'))
            with pytest.raises(RuntimeError, match="Incompatible file commit columns"):
                migration.upgrade()
    finally:
        with bootstrapped_engine.begin() as connection:
            connection.execute(sa.schema.DropSchema(schema, cascade=True))
        with bootstrapped_engine.connect() as reader:
            absent = schema not in sa.inspect(reader).get_schema_names()
            journal.event("schema-cleanup-readback", schema=schema, absent=absent)
            assert absent


@pytest.fixture(scope="module")
def bootstrapped_engine(postgres_service: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[sa.Engine]:
    """Old-schema reconstruction must not include other modules' committed users."""
    with scratch_database(tmp_path_factory.mktemp("bootstrap_migrations")) as engine:
        yield engine


@pytest.fixture
def stored_schema_bootstrap_engine(
    postgres_service: None,
    alembic_cfg: Config,
    tmp_path: Path,
) -> Iterator[sa.Engine]:
    """Reconstruct old identity parents while retaining current model tables.

    Provider downgrade deliberately requires a reviewed export. This empty
    fixture retains those unrelated tables and reconstructs only reversible
    parent revisions, as if a model-first attempt had already added them.
    """

    with scratch_database(tmp_path) as stored_engine:
        with stored_engine.begin() as connection:
            cfg = Config(alembic_cfg.config_file_name)
            cfg.set_main_option(
                "script_location",
                alembic_cfg.get_main_option("script_location"),
            )
            cfg.attributes["connection"] = connection
            # Later revisions rename and drop what earlier ones add. Only their own
            # downgrade restores the old names; a stamp would leave both in place.
            command.downgrade(cfg, _BEFORE_REPLACED_COLUMNS)
            rewind_enterprise_web_login(cfg)
            command.stamp(cfg, _PRE_PROVIDER_REVISION)
            command.downgrade(cfg, _PRE_USER_ACCOUNT_REVISION)
        yield stored_engine


def test_migration_chain_is_linear_and_loadable(alembic_cfg):
    """迁移脚本链可全量加载、无分叉（单 head）、base→head 链路无断裂。"""
    script = ScriptDirectory.from_config(alembic_cfg)
    heads = script.get_heads()
    assert len(heads) == 1, f"迁移链出现分叉 heads: {heads}"

    revisions = list(script.walk_revisions("base", "heads"))
    assert revisions, "迁移目录为空"
    assert revisions[0].revision == heads[0]
    assert revisions[-1].down_revision is None, "链尾不是根迁移（down_revision=None）"


def test_fresh_install_bootstrap_creates_all_model_tables(bootstrapped_engine):
    """fresh-install 引导后，db_models 声明的全部 usr_ai 表真实存在。"""
    inspector = sa.inspect(bootstrapped_engine)
    actual = set(inspector.get_table_names(schema="usr_ai"))
    expected = {table.name for table in Base.metadata.tables.values() if table.schema == "usr_ai"}
    assert expected, "db_models 未声明任何 usr_ai 表？"
    missing = expected - actual
    assert not missing, f"fresh-install 引导后缺表: {sorted(missing)}"
    assert "t_ai_tenant_llms" not in actual


def test_fresh_install_is_stamped_to_head(bootstrapped_engine, alembic_cfg):
    """fresh-install 引导后 alembic_version 已 stamp 到代码 head（镜像生产语义）。"""
    head = ScriptDirectory.from_config(alembic_cfg).get_current_head()
    with bootstrapped_engine.connect() as conn:
        version = conn.execute(sa.text("SELECT version_num FROM usr_ai.alembic_version")).scalar_one()
    assert version == head


def test_embedded_stamp_preserves_application_logging(bootstrapped_engine: sa.Engine, alembic_cfg: Config, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    """An embedded migration must not replace the host's log handlers or mute existing loggers."""
    logger = logging.getLogger("multirag.bootstrap.audit")
    with caplog.at_level(logging.INFO, logger=logger.name):
        logger.info("before stamp")
        with bootstrapped_engine.begin() as connection:
            monkeypatch.setitem(alembic_cfg.attributes, "connection", connection)
            command.stamp(alembic_cfg, "head")
        logger.info("after stamp")
    assert [record.getMessage() for record in caplog.records if record.name == logger.name] == ["before stamp", "after stamp"]


@pytest.fixture
def llm_catalog_engine(postgres_service: None, tmp_path: Path) -> Iterator[sa.Engine]:
    """Catalog initialization commits globally, so each case owns a database."""
    with scratch_database(tmp_path) as engine:
        yield engine


@pytest.mark.parametrize("existing_chat", [False, True], ids=["fresh", "partial-catalog"])
def test_futurmix_catalog_initialization_is_complete_and_repeatable(llm_catalog_engine: sa.Engine, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, existing_chat: bool) -> None:
    """Exercise startup commits and chat/vision lookup against real composite keys."""
    import json

    from api.db.db_models import LLM, TenantModel, TenantModelInstance, TenantModelProvider
    from api.db.init_data import init_llm_factory
    from api.db.joint_services.tenant_model_service import get_model_config_by_id
    from api.db.model_contract import MODEL_TYPE_BITS
    from common import settings

    catalog = json.loads((Path(__file__).parents[2] / "configs/llm_factories.json").read_text())
    factory = next(f for f in catalog["factory_llm_infos"] if f["name"] == "FuturMix")
    monkeypatch.setattr(settings, "FACTORY_LLM_INFOS", [factory])
    tenant_id = uuid.uuid4().hex

    def register(db: Session, owner: str, model_name: str, *kinds: str, used_tokens: int = 0) -> str:
        provider_id, instance_id, identifier = (uuid.uuid4().hex for _ in range(3))
        db.add(TenantModelProvider(id=provider_id, tenant_id=owner, provider_name="FuturMix", status="active"))
        db.flush()
        db.add(TenantModelInstance(id=instance_id, provider_id=provider_id, instance_name="fixture", api_key="fixture-key", base_url="", region="", status="active"))
        db.flush()
        db.add(
            TenantModel(
                id=identifier,
                provider_id=provider_id,
                instance_id=instance_id,
                model_name=model_name,
                model_type=sum(MODEL_TYPE_BITS[kind] for kind in kinds),
                extra={"max_tokens": 8192, "is_tools": True},
                used_tokens=used_tokens,
            )
        )
        return identifier

    # A retired catalog entry may still have a registered tenant model.
    with Session(llm_catalog_engine) as db:
        if existing_chat:
            db.add(LLM(fid="FuturMix", llm_name="gpt-4o", mdl_type="chat", tags="CHAT"))
        chat_id = register(db, tenant_id, "gpt-4o", "chat", used_tokens=37)
        db.commit()

    for _ in range(2):
        caplog.clear()
        with Session(llm_catalog_engine) as db:
            init_llm_factory(db)
        assert not [r.message for r in caplog.records if "初始化 LLM" in r.message and "失败" in r.message]
        # A separate connection reads the initializer's committed results.
        with Session(llm_catalog_engine) as db:
            rows = list(db.scalars(sa.select(LLM).where(LLM.fid == "FuturMix")))
            assert {r.llm_name: r.mdl_type for r in rows} == {m["llm_name"]: m["mdl_type"] for m in factory["llm"]}
            vision = next(r for r in rows if r.llm_name == "gpt-5.5")
            assert vision.mdl_type == "chat" and "IMAGE2TEXT" in vision.tags.split(",")
            existing = db.get(TenantModel, chat_id)
            assert existing is not None
            assert (existing.model_types, db.get(TenantModelInstance, existing.instance_id).api_key, existing.used_tokens) == (["chat"], "fixture-key", 37)

    # New registrations use one multimodal row; existing chat tenants stay intact.
    multimodal_tenant = uuid.uuid4().hex
    with Session(llm_catalog_engine) as db:
        multimodal_id = register(db, multimodal_tenant, "gpt-5.5", "chat", "image2text")
        db.commit()
    with Session(llm_catalog_engine) as db:
        configs = [get_model_config_by_id(db, multimodal_id, tenant_id=multimodal_tenant, model_type=kind) for kind in ("chat", "image2text")]
        assert configs[0]["id"] == configs[1]["id"] == multimodal_id
        assert [c["mdl_type"] for c in configs] == ["chat", "image2text"]
        assert all(c["llm_factory"] == "FuturMix" and c["is_tools"] for c in configs)


def test_model_first_existing_database_can_upgrade_candidate_revision(
    postgres_service: None,
    alembic_cfg: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The latest migration accepts a model-first schema stamped at its direct parents.

    Historical migrations are immutable and cannot be expected to recognize the
    schema of a future head.  Stored old-schema upgrade paths are covered by each
    migration's dedicated integration tests.
    """
    from api.db import db_models

    script = ScriptDirectory.from_config(alembic_cfg)
    head = script.get_current_head()
    assert head is not None
    head_revision = script.get_revision(head)
    assert head_revision is not None
    predecessor = head_revision.down_revision
    parents = (predecessor,) if isinstance(predecessor, str) else predecessor
    assert parents, "latest migration must have at least one direct predecessor"
    cfg = Config(alembic_cfg.config_file_name)
    cfg.set_main_option(
        "script_location",
        alembic_cfg.get_main_option("script_location"),
    )
    user_id = uuid.uuid4().hex
    identity = {"id": user_id, "nickname": "Pre-upgrade user", "account_kind": UserAccountKind.EXTERNAL.value}
    expected_columns = {(table.schema, table.name): set(table.columns.keys()) for table in Base.metadata.tables.values() if table.schema == "usr_ai"}
    version_options = {"version_table_schema": "usr_ai"}
    journal = ResourceJournal("model-first-candidate-upgrade")
    with scratch_database(tmp_path) as engine:
        with engine.begin() as connection:
            cfg.attributes["connection"] = connection
            command.stamp(cfg, list(parents), purge=True)
            connection.execute(sa.insert(User.__table__).values(**identity))
        with engine.connect() as reader:
            assert set(MigrationContext.configure(reader, opts=version_options).get_current_heads()) == set(parents)
        monkeypatch.setattr(db_models, "engine", engine)
        assert db_models.upgrade_database_tables() == "数据库迁移成功完成"
        with engine.connect() as reader:
            assert MigrationContext.configure(reader, opts=version_options).get_current_heads() == (head,)
            actual_identity = reader.execute(sa.select(User.id, User.nickname, User.account_kind).where(User.id == user_id)).mappings().one()
            assert actual_identity == identity
            actual_columns = sa.inspect(reader).get_multi_columns(schema="usr_ai", filter_names=[name for _, name in expected_columns])
            assert {table: {column["name"] for column in columns} for table, columns in actual_columns.items()} == expected_columns
        assert db_models.upgrade_database_tables() == "数据库已经是最新版本"
        journal.event(
            "model-first-candidate-upgrade-readback",
            database=engine.url.database,
            parents=parents,
            head=head,
            modeled_table_count=len(expected_columns),
            entry_point="upgrade_database_tables",
        )


def test_schema_cli_checks_without_ddl_until_migration_requested(postgres_service: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.db import db_models

    with scratch_database(tmp_path, bootstrap=False) as engine:
        with engine.begin() as connection:
            connection.execute(sa.text("CREATE SCHEMA usr_ai"))
        monkeypatch.setattr(db_models, "engine", engine)
        script = Path(db_models.__file__).with_name("schema_bootstrap.py")

        def invoke(*args: str) -> None:
            monkeypatch.setattr(sys, "argv", [str(script), *args])
            runpy.run_path(str(script), run_name="__main__")

        with pytest.raises(RuntimeError, match="--migrate"):
            invoke()
        with pytest.raises(SystemExit) as invalid:
            invoke("--mig")
        assert invalid.value.code == 2
        assert not sa.inspect(engine).get_table_names(schema="usr_ai")

        invoke("--migrate")
        after = sa.inspect(engine).get_table_names(schema="usr_ai")
        assert "alembic_version" in after and User.__tablename__ in after
        with engine.begin() as connection:
            # A stamped database may still be incomplete after an interrupted repair.
            connection.execute(sa.text("DROP TABLE usr_ai.t_ai_user_canvas_version"))
        with pytest.raises(RuntimeError, match="t_ai_user_canvas_version"):
            invoke()
        assert "t_ai_user_canvas_version" not in sa.inspect(engine).get_table_names(schema="usr_ai")
        invoke("--migrate")
        assert "t_ai_user_canvas_version" in sa.inspect(engine).get_table_names(schema="usr_ai")
        statements: list[str] = []

        def capture(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool) -> None:
            statements.append(statement.strip().split(maxsplit=1)[0].upper())

        sa.event.listen(engine, "before_cursor_execute", capture)
        try:
            invoke()
        finally:
            sa.event.remove(engine, "before_cursor_execute", capture)
        assert set(statements) == {"SELECT"}


def test_stored_database_bootstrap_migrates_parents_before_model_first_children(
    stored_schema_bootstrap_engine: sa.Engine,
    alembic_cfg: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Production orchestration upgrades an old parent before creating new children."""

    from api.db import db_models, schema_bootstrap

    before = sa.inspect(stored_schema_bootstrap_engine)
    assert not before.has_table(
        "t_ai_identity_provider_channel_links",
        schema="usr_ai",
    )
    assert {
        str(item["name"])
        for item in before.get_unique_constraints(
            "t_ai_chat_channels",
            schema="usr_ai",
        )
    }.isdisjoint(
        {
            "uq_chat_channels_tenant_scope",
            "uq_chat_channels_identity_scope",
        },
    )

    monkeypatch.setattr(schema_bootstrap, "engine", stored_schema_bootstrap_engine)
    monkeypatch.setattr(db_models, "engine", stored_schema_bootstrap_engine)

    with pytest.raises(RuntimeError, match="--migrate"):
        schema_bootstrap.bootstrap_database_schema()
    assert not sa.inspect(stored_schema_bootstrap_engine).has_table("t_ai_identity_provider_channel_links", schema="usr_ai")
    schema_bootstrap.bootstrap_database_schema(migrate=True)
    schema_bootstrap.bootstrap_database_schema()

    head = ScriptDirectory.from_config(alembic_cfg).get_current_head()
    with stored_schema_bootstrap_engine.connect() as connection:
        version = connection.execute(
            sa.text("SELECT version_num FROM usr_ai.alembic_version"),
        ).scalar_one()
    assert version == head

    after = sa.inspect(stored_schema_bootstrap_engine)
    assert after.has_table(
        "t_ai_identity_provider_channel_links",
        schema="usr_ai",
    )
    chat_uniques = {
        str(item["name"])
        for item in after.get_unique_constraints(
            "t_ai_chat_channels",
            schema="usr_ai",
        )
    }
    assert {
        "uq_chat_channels_tenant_scope",
        "uq_chat_channels_identity_scope",
    } <= chat_uniques
    membership_indexes = {str(item["name"]): item for item in after.get_indexes("t_ai_user_tenants", schema="usr_ai")}
    active_membership = membership_indexes["uq_user_tenants_active_tenant_user"]
    assert active_membership["unique"] is True
    assert "status" in str(
        active_membership["dialect_options"]["postgresql_where"],
    )


def test_fresh_install_supports_multiple_external_users_without_email(
    bootstrapped_engine: sa.Engine,
) -> None:
    """PostgreSQL keeps non-null email unique while allowing external-only users."""

    inspector = sa.inspect(bootstrapped_engine)
    columns = {column["name"]: column for column in inspector.get_columns("t_ai_users", schema="usr_ai")}
    assert columns["email"]["nullable"] is True
    assert columns["account_kind"]["nullable"] is False
    assert columns["account_kind"]["type"].length == 16

    check_names = {constraint["name"] for constraint in inspector.get_check_constraints("t_ai_users", schema="usr_ai")}
    assert {
        "ck_users_account_kind",
        "ck_users_external_password_null",
        "ck_users_password_account_email",
    } <= check_names

    def _external_values(user_id: str) -> dict[str, object]:
        return {
            "id": user_id,
            "nickname": "External User",
            "email": None,
            "password": None,
            "account_kind": UserAccountKind.EXTERNAL.value,
            "is_authenticated": True,
            "is_active": True,
            "is_anonymous": False,
        }

    connection = bootstrapped_engine.connect()
    transaction = connection.begin()
    try:
        connection.execute(sa.insert(User.__table__), [_external_values("external-null-1"), _external_values("external-null-2")])
        connection.execute(
            sa.insert(User.__table__),
            [
                {
                    **_external_values("external-with-email"),
                    "email": "external@example.test",
                },
                {
                    **_external_values("legacy-local-no-password"),
                    "email": "local@example.test",
                    "account_kind": UserAccountKind.LOCAL.value,
                },
            ],
        )
        count = connection.execute(sa.select(sa.func.count()).select_from(User).where(User.email.is_(None))).scalar_one()
        assert count >= 2

        with Session(bind=connection) as session:
            assert UserService.query_password_user_by_email(session, "external@example.test") is None
            local_user = UserService.query_password_user_by_email(session, "local@example.test")
            assert local_user is not None
            assert local_user.password is None

        invalid_external = _external_values("external-with-password")
        invalid_external["password"] = _NON_SECRET_PLACEHOLDER
        savepoint = connection.begin_nested()
        try:
            with pytest.raises(IntegrityError):
                connection.execute(sa.insert(User.__table__).values(**invalid_external))
        finally:
            savepoint.rollback()

        duplicate_email = _external_values("duplicate-non-null-email")
        duplicate_email["email"] = "external@example.test"
        savepoint = connection.begin_nested()
        try:
            with pytest.raises(IntegrityError):
                connection.execute(sa.insert(User.__table__).values(**duplicate_email))
        finally:
            savepoint.rollback()
    finally:
        transaction.rollback()
        connection.close()


def test_existing_user_migration_backfills_local_and_round_trips(
    bootstrapped_engine: sa.Engine,
    alembic_cfg: Config,
) -> None:
    """The stored-data path is deterministic and reversible before external JIT."""

    cfg = Config(alembic_cfg.config_file_name)
    cfg.set_main_option("script_location", alembic_cfg.get_main_option("script_location"))
    connection = bootstrapped_engine.connect()
    transaction = connection.begin()
    try:
        connection.execute(
            sa.insert(User.__table__).values(
                id="legacy-user",
                nickname="Legacy User",
                email="legacy@example.test",
                password=None,
                account_kind=UserAccountKind.LOCAL.value,
                is_authenticated=True,
                is_active=True,
                is_anonymous=False,
            )
        )
        connection.execute(sa.text("DROP INDEX usr_ai.ix_usr_ai_t_ai_users_account_kind"))
        for constraint in (
            "ck_users_password_account_email",
            "ck_users_external_password_null",
            "ck_users_account_kind",
        ):
            connection.execute(sa.text(f"ALTER TABLE usr_ai.t_ai_users DROP CONSTRAINT {constraint}"))
        connection.execute(sa.text("ALTER TABLE usr_ai.t_ai_users DROP COLUMN account_kind"))
        connection.execute(sa.text("ALTER TABLE usr_ai.t_ai_users ALTER COLUMN email SET NOT NULL"))
        connection.execute(
            sa.text("UPDATE usr_ai.alembic_version SET version_num = :revision"),
            {"revision": _PRE_USER_ACCOUNT_REVISION},
        )
        cfg.attributes["connection"] = connection

        command.upgrade(cfg, _USER_ACCOUNT_REVISION)

        assert connection.execute(sa.text("SELECT account_kind FROM usr_ai.t_ai_users WHERE id = 'legacy-user'")).scalar_one() == UserAccountKind.LOCAL.value
        assert connection.execute(sa.text("SELECT version_num FROM usr_ai.alembic_version")).scalar_one() == _USER_ACCOUNT_REVISION

        command.downgrade(cfg, _PRE_USER_ACCOUNT_REVISION)

        downgraded_columns = {column["name"]: column for column in sa.inspect(connection).get_columns("t_ai_users", schema="usr_ai")}
        assert "account_kind" not in downgraded_columns
        assert downgraded_columns["email"]["nullable"] is False

        command.upgrade(cfg, _USER_ACCOUNT_REVISION)
        assert connection.execute(sa.text("SELECT account_kind FROM usr_ai.t_ai_users WHERE id = 'legacy-user'")).scalar_one() == UserAccountKind.LOCAL.value
    finally:
        transaction.rollback()
        connection.close()


def test_existing_oauth_users_migrate_to_external_or_hybrid(
    bootstrapped_engine: sa.Engine,
    alembic_cfg: Config,
) -> None:
    """Legacy OAuth rows keep their non-password authentication classification."""

    cfg = Config(alembic_cfg.config_file_name)
    cfg.set_main_option("script_location", alembic_cfg.get_main_option("script_location"))
    connection = bootstrapped_engine.connect()
    transaction = connection.begin()
    try:
        connection.execute(
            sa.insert(User.__table__),
            [
                {
                    "id": "legacy-oauth-only",
                    "nickname": "OAuth Only",
                    "email": "oauth-only@example.test",
                    "password": None,
                    "account_kind": UserAccountKind.LOCAL.value,
                    "login_channel": "github",
                    "is_authenticated": True,
                    "is_active": True,
                    "is_anonymous": False,
                },
                {
                    "id": "legacy-oauth-password",
                    "nickname": "OAuth And Password",
                    "email": "oauth-password@example.test",
                    "password": "legacy-hash",
                    "account_kind": UserAccountKind.LOCAL.value,
                    "login_channel": "oidc",
                    "is_authenticated": True,
                    "is_active": True,
                    "is_anonymous": False,
                },
            ],
        )
        connection.execute(sa.text("DROP INDEX usr_ai.ix_usr_ai_t_ai_users_account_kind"))
        for constraint in (
            "ck_users_password_account_email",
            "ck_users_external_password_null",
            "ck_users_account_kind",
        ):
            connection.execute(sa.text(f"ALTER TABLE usr_ai.t_ai_users DROP CONSTRAINT {constraint}"))
        connection.execute(sa.text("ALTER TABLE usr_ai.t_ai_users DROP COLUMN account_kind"))
        connection.execute(sa.text("ALTER TABLE usr_ai.t_ai_users ALTER COLUMN email SET NOT NULL"))
        connection.execute(
            sa.text("UPDATE usr_ai.alembic_version SET version_num = :revision"),
            {"revision": _PRE_USER_ACCOUNT_REVISION},
        )
        cfg.attributes["connection"] = connection

        command.upgrade(cfg, _USER_ACCOUNT_REVISION)

        classified = dict(connection.execute(sa.text("SELECT id, account_kind FROM usr_ai.t_ai_users WHERE id IN ('legacy-oauth-only', 'legacy-oauth-password')")).all())
        assert classified == {
            "legacy-oauth-only": UserAccountKind.EXTERNAL.value,
            "legacy-oauth-password": UserAccountKind.HYBRID.value,
        }

        command.downgrade(cfg, _PRE_USER_ACCOUNT_REVISION)
        downgraded = connection.execute(
            sa.text(
                """
                SELECT id, login_channel, password
                FROM usr_ai.t_ai_users
                WHERE id IN ('legacy-oauth-only', 'legacy-oauth-password')
                ORDER BY id
                """
            )
        ).all()
        assert downgraded == [
            ("legacy-oauth-only", "github", None),
            ("legacy-oauth-password", "oidc", "legacy-hash"),
        ]

        command.upgrade(cfg, _USER_ACCOUNT_REVISION)
        reclassified = dict(connection.execute(sa.text("SELECT id, account_kind FROM usr_ai.t_ai_users WHERE id IN ('legacy-oauth-only', 'legacy-oauth-password')")).all())
        assert reclassified == classified
    finally:
        transaction.rollback()
        connection.close()


@pytest.mark.parametrize(
    ("account_kind", "email", "login_channel", "password", "message"),
    [
        (UserAccountKind.EXTERNAL.value, None, "feishu", None, r"users without email"),
        (
            UserAccountKind.EXTERNAL.value,
            "external-downgrade@example.test",
            None,
            None,
            r"account kinds that legacy columns cannot reconstruct",
        ),
        (
            UserAccountKind.HYBRID.value,
            "hybrid-downgrade@example.test",
            None,
            None,
            r"account kinds that legacy columns cannot reconstruct",
        ),
    ],
)
def test_user_migration_refuses_downgrade_that_would_destroy_external_identity(
    bootstrapped_engine: sa.Engine,
    alembic_cfg: Config,
    account_kind: str,
    email: str | None,
    login_channel: str | None,
    password: str | None,
    message: str,
) -> None:
    """Downgrade must not invent an email or silently discard an external user."""

    cfg = Config(alembic_cfg.config_file_name)
    cfg.set_main_option("script_location", alembic_cfg.get_main_option("script_location"))
    connection = bootstrapped_engine.connect()
    transaction = connection.begin()
    try:
        connection.execute(
            sa.insert(User.__table__).values(
                id="external-downgrade-guard",
                nickname="External User",
                email=email,
                password=password,
                account_kind=account_kind,
                login_channel=login_channel,
                is_authenticated=True,
                is_active=True,
                is_anonymous=False,
            )
        )
        # Target this identity revision's data-loss guard while retaining
        # unrelated newer tables, whose downgrade has a separate export guard.
        connection.execute(
            sa.text("UPDATE usr_ai.alembic_version SET version_num = :revision"),
            {"revision": _USER_ACCOUNT_REVISION},
        )
        cfg.attributes["connection"] = connection

        with pytest.raises(RuntimeError, match=message):
            command.downgrade(cfg, _PRE_USER_ACCOUNT_REVISION)

        columns = {column["name"] for column in sa.inspect(connection).get_columns("t_ai_users", schema="usr_ai")}
        assert "account_kind" in columns
        assert connection.execute(sa.text("SELECT version_num FROM usr_ai.alembic_version")).scalar_one() == _USER_ACCOUNT_REVISION
    finally:
        transaction.rollback()
        connection.close()


def test_provider_revision_refuses_destructive_downgrade(
    bootstrapped_engine: sa.Engine,
    alembic_cfg: Config,
) -> None:
    """Historical fixture targeting must not weaken provider export protection."""

    cfg = Config(alembic_cfg.config_file_name)
    cfg.set_main_option("script_location", alembic_cfg.get_main_option("script_location"))
    with bootstrapped_engine.connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(
                sa.text("UPDATE usr_ai.alembic_version SET version_num = :revision"),
                {"revision": _PROVIDER_REVISION},
            )
            cfg.attributes["connection"] = connection
            with pytest.raises(RuntimeError, match="reviewed data export"):
                command.downgrade(cfg, _PRE_PROVIDER_REVISION)

            assert connection.execute(sa.text("SELECT version_num FROM usr_ai.alembic_version")).scalar_one() == _PROVIDER_REVISION
            assert all(sa.inspect(connection).has_table(name, schema="usr_ai") for name in ("t_ai_tenant_model_providers", "t_ai_tenant_model_instances", "t_ai_tenant_models"))
        finally:
            transaction.rollback()


def test_sync_cursor_columns_are_native_timestamptz(bootstrapped_engine):
    """Sync cursors must retain timezone semantics in PostgreSQL itself."""
    columns = {column["name"]: column for column in sa.inspect(bootstrapped_engine).get_columns("t_ai_sync_logs", schema="usr_ai")}
    for column_name in ("time_started", "poll_range_start", "poll_range_end"):
        column_type = columns[column_name]["type"]
        assert isinstance(column_type, sa.DateTime)
        assert column_type.timezone is True


def test_missing_model_indexes_repaired_once(pg_scratch_engine: sa.Engine) -> None:
    from api.db.db_models import ensure_model_indexes

    metadata = sa.MetaData(schema="usr_ai")
    table = sa.Table("repair_test", metadata, sa.Column("a", sa.Integer), sa.Column("b", sa.Integer))
    with pg_scratch_engine.begin() as connection:
        connection.execute(sa.text("CREATE SCHEMA IF NOT EXISTS usr_ai"))
        table.create(connection)
        connection.execute(sa.text("CREATE UNIQUE INDEX prior ON usr_ai.repair_test (a)"))
        connection.execute(sa.text("CREATE INDEX partial ON usr_ai.repair_test (b) WHERE a > 0"))
        sa.Index("ordinary_a", table.c.a)
        sa.Index("ordinary_b", table.c.b)
        sa.Index("unique_pair", table.c.a, table.c.b, unique=True)
        ensure_model_indexes(connection, metadata)
    with pg_scratch_engine.begin() as connection:
        ensure_model_indexes(connection, metadata)
        stored = sa.inspect(connection).get_indexes(table.name, schema="usr_ai")
        assert {index["name"]: bool(index["unique"]) for index in stored} == {"prior": True, "partial": False, "ordinary_b": False, "unique_pair": True}
        connection.execute(sa.text("DROP INDEX usr_ai.unique_pair"))
        connection.execute(sa.text("CREATE INDEX unique_pair ON usr_ai.repair_test (b,a)"))
        with pytest.raises(RuntimeError, match="Conflicting index"):
            ensure_model_indexes(connection, metadata)
