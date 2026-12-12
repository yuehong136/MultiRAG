"""route Feishu web sign-in through an enterprise connection (EIM-ADR-29)

Revision ID: c7e9b1d3f5a7
Revises: b4d6f8a0c2e4
Create Date: 2026-12-07 00:00:00.000000

An enterprise connection (Provider Account) gains ``web_login_enabled``: people
of that organisation who sign in on the web with the connection's app go
through EIM. A first binding may now target the account that already holds the
same app-scoped login identity, recorded as ``login_identity``.

A model-first database stamped at the parent already has both changes; the
column is then left alone and the checks are rewritten to the same text.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c7e9b1d3f5a7"
down_revision: str | None = "b4d6f8a0c2e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "usr_ai"
ACCOUNTS = "t_ai_identity_provider_accounts"
EVENTS = "t_ai_identity_binding_events"
COLUMN = "web_login_enabled"
METHOD = "ck_identity_binding_events_method"
SHAPE = "ck_identity_binding_events_method_shape"

_KINDS = (
    "AND ((previous_account_kind = 'local' AND result_account_kind = 'hybrid') "
    "OR (previous_account_kind = 'external' AND result_account_kind = 'external') "
    "OR (previous_account_kind = 'hybrid' AND result_account_kind = 'hybrid')))"
)
_OLD_SHAPE = (
    "(binding_method = 'jit' AND actor_user_id IS NULL AND link_code_id IS NULL "
    "AND previous_account_kind IS NULL AND result_account_kind = 'external') "
    "OR (binding_method = 'preprovisioned' AND actor_user_id IS NULL "
    f"AND link_code_id IS NULL AND previous_account_kind IS NOT NULL {_KINDS} "
    "OR (binding_method = 'link_code' AND actor_user_id = target_user_id "
    f"AND link_code_id IS NOT NULL AND previous_account_kind IS NOT NULL {_KINDS}"
)
_NEW_SHAPE = f"{_OLD_SHAPE} OR (binding_method = 'login_identity' AND (actor_user_id IS NULL OR actor_user_id = target_user_id) AND link_code_id IS NULL AND previous_account_kind IS NOT NULL {_KINDS}"
_OLD_METHODS = "binding_method IN ('jit', 'preprovisioned', 'link_code')"
_NEW_METHODS = "binding_method IN ('jit', 'preprovisioned', 'link_code', 'login_identity')"


def _replace_checks(methods: str, shape: str) -> None:
    qualified = f'"{SCHEMA}"."{EVENTS}"'
    for name, condition in ((METHOD, methods), (SHAPE, shape)):
        op.execute(f'ALTER TABLE {qualified} DROP CONSTRAINT IF EXISTS "{name}"')
        op.execute(f'ALTER TABLE {qualified} ADD CONSTRAINT "{name}" CHECK ({condition})')


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {column["name"] for column in inspector.get_columns(ACCOUNTS, schema=SCHEMA)}
    if COLUMN not in columns:
        op.add_column(
            ACCOUNTS,
            sa.Column(COLUMN, sa.Boolean(), nullable=False, server_default=sa.text("false")),
            schema=SCHEMA,
        )
    _replace_checks(_NEW_METHODS, _NEW_SHAPE)


def downgrade() -> None:
    bind = op.get_bind()
    enabled = bind.execute(sa.text(f'SELECT EXISTS (SELECT 1 FROM "{SCHEMA}"."{ACCOUNTS}" WHERE {COLUMN})')).scalar_one()
    if enabled:
        raise RuntimeError("refusing to downgrade while an enterprise connection is used for web sign-in")
    bound = bind.execute(sa.text(f'SELECT EXISTS (SELECT 1 FROM "{SCHEMA}"."{EVENTS}" WHERE binding_method = \'login_identity\')')).scalar_one()
    if bound:
        raise RuntimeError("refusing to downgrade: identities were bound through a login identity")
    _replace_checks(_OLD_METHODS, _OLD_SHAPE)
    op.drop_column(ACCOUNTS, COLUMN, schema=SCHEMA)
