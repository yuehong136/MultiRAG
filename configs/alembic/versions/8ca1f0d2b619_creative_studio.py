"""Private creative projects, cuts, source media and recoverable tasks."""

from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "8ca1f0d2b619"
down_revision = "6d33b125a704"
branch_labels = None
depends_on = None
_SCHEMA = "usr_ai"
_PREFIX = "t_ai_studio_"
_TABLES = ("project", "branch", "revision", "asset", "job")


def _ref(field: str, target: str, *, optional: bool = False) -> sa.Column:
    return sa.Column(field, sa.String(32), sa.ForeignKey(f"{_SCHEMA}.{_PREFIX}{target}.id"), nullable=optional)


def _create(name: str, *columns: Any) -> None:
    if sa.inspect(op.get_bind()).has_table(_PREFIX + name, schema=_SCHEMA):
        return
    scope = ["tenant_id", "owner_id"] if name == "project" else ["branch_id" if name == "revision" else "project_id"]
    op.create_table(
        _PREFIX + name,
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("tenant_id", sa.String(32), nullable=False),
        sa.Column("owner_id", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("request_id", sa.String(96), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        *columns,
        sa.UniqueConstraint(*scope, "request_id", name=f"uq_studio_{name}_request"),
        schema=_SCHEMA,
    )


def upgrade() -> None:
    _create("project", sa.Column("title", sa.String(140), nullable=False), sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False))
    _create(
        "branch",
        _ref("project_id", "project"),
        sa.Column("title", sa.String(80), nullable=False),
        sa.Column("head", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "title", name="uq_studio_branch_title"),
        sa.CheckConstraint("head > 0", name="ck_studio_branch_head"),
    )
    _create(
        "revision",
        _ref("branch_id", "branch"),
        _ref("parent_id", "revision", optional=True),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("label", sa.String(120), nullable=False),
        sa.Column("document", JSONB(), nullable=False),
        sa.Column("impact", JSONB(), nullable=False),
        sa.UniqueConstraint("branch_id", "number", name="uq_studio_revision_number"),
        sa.CheckConstraint("number > 0", name="ck_studio_revision_number"),
    )
    _create(
        "asset",
        _ref("project_id", "project"),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("properties", JSONB(), nullable=False),
        sa.Column("files", JSONB(), nullable=False),
        sa.Column("origin", JSONB(), nullable=False),
        sa.CheckConstraint("kind IN ('image','video','audio') AND size > 0", name="ck_studio_asset_kind"),
    )
    _create(
        "job",
        _ref("project_id", "project"),
        _ref("revision_id", "revision"),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease", sa.String(32), nullable=True),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("result", JSONB(), nullable=False),
        sa.CheckConstraint("kind IN ('plan','review','package') AND state IN ('queued','running','complete','failed','interrupted','cancelled')", name="ck_studio_job_state"),
    )
    for table, name, keys in (
        ("project", "ix_studio_project_recent", ["tenant_id", "owner_id", "updated_at", "id"]),
        ("asset", "ix_studio_asset_recent", ["project_id", "created_at"]),
        ("job", "ix_studio_job_recent", ["project_id", "created_at"]),
        ("job", "ix_studio_job_due", ["state", "due_at"]),
    ):
        if not any(i["name"] == name for i in sa.inspect(op.get_bind()).get_indexes(_PREFIX + table, schema=_SCHEMA)):
            op.create_index(name, _PREFIX + table, keys, schema=_SCHEMA, postgresql_where=sa.text("state IN ('queued','running')") if name.endswith("_due") else None)


def downgrade() -> None:
    db = op.get_bind()
    for name in _TABLES:
        if db.scalar(sa.text(f'SELECT EXISTS (SELECT 1 FROM "{_SCHEMA}"."{_PREFIX}{name}")')):
            raise RuntimeError("Cairvo Studio data exists. Retain the project tables.")
    for name in reversed(_TABLES):
        op.drop_table(_PREFIX + name, schema=_SCHEMA)
