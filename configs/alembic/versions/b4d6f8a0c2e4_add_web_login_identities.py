"""add web login identities and registration requests (EIM-ADR-29)

Revision ID: b4d6f8a0c2e4
Revises: 9f6a3c1d7e2b
Create Date: 2026-12-07 00:00:00.000000

The basic Feishu web-login tier binds an app-scoped provider subject to a
platform account and keeps sign-ups that wait for an administrator. Each table
is skipped when a model-first bootstrap already created it, so both bootstrap
paths end in the same schema.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b4d6f8a0c2e4"
down_revision: str | None = "9f6a3c1d7e2b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "usr_ai"
IDENTITIES = "t_ai_user_login_identities"
REQUESTS = "t_ai_login_registration_requests"
USERS = f"{SCHEMA}.t_ai_users.id"


def _base_columns() -> list[sa.Column]:
    return [
        sa.Column("create_date", sa.DateTime(), nullable=True),
        sa.Column("update_date", sa.DateTime(), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=True),
        sa.Column("update_time", sa.BigInteger(), nullable=True),
    ]


def _create_index(table: str, column: str) -> None:
    op.create_index(f"ix_{SCHEMA}_{table}_{column}", table, [column], schema=SCHEMA)


def _profile_columns() -> list[sa.Column]:
    return [
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("issuer", sa.String(length=128), nullable=False),
        sa.Column("subject", sa.String(length=128), nullable=False),
        sa.Column("union_id", sa.String(length=128), nullable=True),
        sa.Column("tenant_key", sa.String(length=128), nullable=True),
        sa.Column("display_name", sa.String(length=255), nullable=True),
        sa.Column("avatar_url", sa.String(length=1024), nullable=True),
    ]


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(IDENTITIES, schema=SCHEMA):
        op.create_table(
            IDENTITIES,
            *_base_columns(),
            sa.Column("id", sa.String(length=32), nullable=False),
            sa.Column("user_id", sa.String(length=32), nullable=False),
            *_profile_columns(),
            sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(["user_id"], [USERS], name="fk_user_login_identities_user_id", ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id", name="pk_t_ai_user_login_identities"),
            sa.UniqueConstraint("provider", "issuer", "subject", name="uq_user_login_identities_provider_issuer_subject"),
            sa.UniqueConstraint("user_id", "provider", "issuer", name="uq_user_login_identities_user_provider_issuer"),
            schema=SCHEMA,
        )
        for column in ("create_date", "update_date", "create_time", "update_time", "user_id", "union_id"):
            _create_index(IDENTITIES, column)

    if not inspector.has_table(REQUESTS, schema=SCHEMA):
        op.create_table(
            REQUESTS,
            *_base_columns(),
            sa.Column("id", sa.String(length=32), nullable=False),
            *_profile_columns(),
            sa.Column("state", sa.String(length=16), server_default=sa.text("'pending'"), nullable=False),
            sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("decided_by", sa.String(length=32), nullable=True),
            sa.Column("user_id", sa.String(length=32), nullable=True),
            sa.CheckConstraint("state IN ('pending', 'approved', 'rejected')", name="ck_login_registration_requests_state"),
            sa.ForeignKeyConstraint(["decided_by"], [USERS], name="fk_login_registration_requests_decided_by", ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["user_id"], [USERS], name="fk_login_registration_requests_user_id", ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id", name="pk_t_ai_login_registration_requests"),
            sa.UniqueConstraint("provider", "issuer", "subject", name="uq_login_registration_requests_provider_issuer_subject"),
            schema=SCHEMA,
        )
        for column in ("create_date", "update_date", "create_time", "update_time"):
            _create_index(REQUESTS, column)
        op.create_index("ix_login_registration_requests_state_requested", REQUESTS, ["state", "requested_at"], schema=SCHEMA)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for table in (REQUESTS, IDENTITIES):
        if inspector.has_table(table, schema=SCHEMA):
            populated = bind.execute(sa.text(f'SELECT EXISTS (SELECT 1 FROM "{SCHEMA}"."{table}" LIMIT 1)')).scalar_one()
            if populated:
                raise RuntimeError(f"refusing to drop non-empty web login table {SCHEMA}.{table}")
    for table in (REQUESTS, IDENTITIES):
        if inspector.has_table(table, schema=SCHEMA):
            op.drop_table(table, schema=SCHEMA)
