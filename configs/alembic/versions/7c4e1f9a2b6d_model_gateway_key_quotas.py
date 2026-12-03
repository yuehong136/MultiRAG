"""A key holds a quota per window, and its rolling window remembers when it opened.

Before, a key had one token quota for a UTC day or month in two columns. It
now has a list with at most one entry per window (``5h``, ``day``, ``week``,
``month``); the quota a key had becomes the list's one entry.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "7c4e1f9a2b6d"
down_revision: str | None = "6a82c0ec4139"
branch_labels: str | None = None
depends_on: str | None = None
SCHEMA = "usr_ai"
TABLE = "t_ai_gateway_keys"
OLD_CHECK = "ck_gateway_keys_quota"


def _qualified() -> str:
    return f"{SCHEMA}.{TABLE}"


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE, schema=SCHEMA)}


def upgrade() -> None:
    columns = _columns()
    if "quotas" not in columns:
        op.add_column(TABLE, sa.Column("quotas", JSONB(), nullable=False, server_default="[]"), schema=SCHEMA)
    if "quota_windows" not in columns:
        op.add_column(TABLE, sa.Column("quota_windows", JSONB(), nullable=False, server_default="{}"), schema=SCHEMA)
    if "token_quota" in columns:
        op.execute(
            f"UPDATE {_qualified()} SET quotas = jsonb_build_array(jsonb_build_object('window', quota_period, 'tokens', token_quota)) WHERE token_quota IS NOT NULL AND quota_period IS NOT NULL"
        )
        op.execute(f"ALTER TABLE {_qualified()} DROP CONSTRAINT IF EXISTS {OLD_CHECK}")
        op.drop_column(TABLE, "token_quota", schema=SCHEMA)
        op.drop_column(TABLE, "quota_period", schema=SCHEMA)


def downgrade() -> None:
    op.add_column(TABLE, sa.Column("token_quota", sa.BigInteger(), nullable=True), schema=SCHEMA)
    op.add_column(TABLE, sa.Column("quota_period", sa.String(8), nullable=True), schema=SCHEMA)
    # The older shape has room for one quota, of a day or a month: a key's daily one is kept before its monthly
    # one, and its quotas for five hours and for a week are lost.
    op.execute(
        f"UPDATE {_qualified()} AS target SET token_quota = (kept.item->>'tokens')::bigint, quota_period = kept.item->>'window' "
        f"FROM (SELECT DISTINCT ON (source.id) source.id, item FROM {_qualified()} AS source, jsonb_array_elements(source.quotas) AS item "
        "WHERE item->>'window' IN ('day', 'month') ORDER BY source.id, item->>'window') AS kept "
        "WHERE kept.id = target.id"
    )
    op.create_check_constraint(
        OLD_CHECK,
        TABLE,
        "(token_quota IS NULL AND quota_period IS NULL) OR (token_quota IS NOT NULL AND quota_period IS NOT NULL AND token_quota > 0 AND quota_period IN ('day', 'month'))",
        schema=SCHEMA,
    )
    op.drop_column(TABLE, "quota_windows", schema=SCHEMA)
    op.drop_column(TABLE, "quotas", schema=SCHEMA)
