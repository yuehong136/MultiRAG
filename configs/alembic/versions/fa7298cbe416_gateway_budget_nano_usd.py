"""Keep the sum of rounded gateway debits separately from reporting spend."""

import sqlalchemy as sa
from alembic import op

revision = "fa7298cbe416"
down_revision = "e51217aa64bf"
branch_labels = None
depends_on = None
SCHEMA = "usr_ai"
_LOGS = "t_ai_gateway_request_logs"
_DAILY = "t_ai_gateway_daily_usage"
_DEBIT = "budget_nano_usd"


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if _DEBIT not in {column["name"] for column in inspector.get_columns(_LOGS, schema=SCHEMA)}:
        # Legacy receipts are rounded individually on read, without rewriting the log table.
        op.add_column(_LOGS, sa.Column(_DEBIT, sa.Numeric(20, 0), nullable=True), schema=SCHEMA)
    if _DEBIT in {column["name"] for column in inspector.get_columns(_DAILY, schema=SCHEMA)}:
        return
    op.add_column(_DAILY, sa.Column(_DEBIT, sa.Numeric(20, 0), nullable=False, server_default="0"), schema=SCHEMA)
    # Retention may have deleted part or all of a bucket. Round each surviving
    # receipt and round only the missing remainder as one amount.
    bind.execute(
        sa.text(f"""
            WITH retained AS (
                SELECT tenant_id, key_id, COALESCE(upstream_model_id, '') AS model_id,
                       (started_at AT TIME ZONE 'UTC')::date AS date, endpoint,
                       SUM(cost) AS spend,
                       SUM(COALESCE(budget_nano_usd, ROUND(cost * 1000000000, 0))) AS debits
                FROM "{SCHEMA}".{_LOGS}
                WHERE cost IS NOT NULL
                GROUP BY 1, 2, 3, 4, 5
            )
            UPDATE "{SCHEMA}".{_DAILY} AS target
            SET budget_nano_usd = COALESCE(r.debits, 0)
                + ROUND((d.spend - COALESCE(r.spend, 0)) * 1000000000, 0)
            FROM "{SCHEMA}".{_DAILY} AS d
            LEFT JOIN retained AS r USING (tenant_id, key_id, model_id, date, endpoint)
            WHERE target.id = d.id AND d.spend <> 0
        """)
    )


def downgrade() -> None:
    op.drop_column(_DAILY, _DEBIT, schema=SCHEMA)
    op.drop_column(_LOGS, _DEBIT, schema=SCHEMA)
