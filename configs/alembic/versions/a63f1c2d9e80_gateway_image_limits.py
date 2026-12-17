"""Track a key's image rate and the image portion of its daily spend."""

import sqlalchemy as sa
from alembic import op

revision = "a63f1c2d9e80"
down_revision = "c8e79f41b650"
branch_labels = None
depends_on = None
SCHEMA = "usr_ai"
_KEYS = "t_ai_gateway_keys"
_DAILY = "t_ai_gateway_daily_usage"
_CHECK = "ck_gateway_keys_ipm"


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "ipm_limit" not in {col["name"] for col in inspector.get_columns(_KEYS, schema=SCHEMA)}:
        op.add_column(_KEYS, sa.Column("ipm_limit", sa.Integer(), nullable=True), schema=SCHEMA)
    if _CHECK not in {check["name"] for check in inspector.get_check_constraints(_KEYS, schema=SCHEMA)}:
        op.create_check_constraint(_CHECK, _KEYS, "ipm_limit IS NULL OR ipm_limit > 0", schema=SCHEMA)
    if "image_spend" in {col["name"] for col in inspector.get_columns(_DAILY, schema=SCHEMA)}:
        return
    op.add_column(_DAILY, sa.Column("image_spend", sa.Numeric(20, 10), nullable=False, server_default="0"), schema=SCHEMA)
    # Direct image costs survive log retention. Hosted costs can only be recovered from recorded tool details.
    bind.execute(sa.text(f"""UPDATE "{SCHEMA}".{_DAILY} SET image_spend = spend WHERE endpoint IN ('images.generations', 'images.edits')"""))
    bind.execute(
        sa.text(f"""
            UPDATE "{SCHEMA}".{_DAILY} d SET image_spend = t.image_cost
            FROM (
                SELECT tenant_id, key_id, COALESCE(upstream_model_id, '') AS model_id,
                    (started_at AT TIME ZONE 'UTC')::date AS day,
                    SUM((usage_details -> 'image_generation' ->> 'cost_usd')::numeric) AS image_cost
                FROM "{SCHEMA}".t_ai_gateway_request_logs
                WHERE endpoint = 'responses' AND usage_details -> 'image_generation' ->> 'cost_usd' IS NOT NULL
                GROUP BY 1, 2, 3, 4
            ) t
            WHERE d.endpoint = 'responses' AND d.tenant_id = t.tenant_id AND d.key_id = t.key_id
                AND d.model_id = t.model_id AND d.date = t.day
        """)
    )


def downgrade() -> None:
    # Do not silently reopen a restricted key on an older gateway.
    op.execute(sa.text(f'LOCK TABLE "{SCHEMA}".{_KEYS} IN ACCESS EXCLUSIVE MODE'))
    if op.get_bind().scalar(
        sa.text(f"""
        SELECT EXISTS(SELECT 1 FROM "{SCHEMA}".{_KEYS}
            WHERE ipm_limit IS NOT NULL OR quotas @> '[{{"unit":"image_usd"}}]'::jsonb)
    """)
    ):
        raise RuntimeError("Back up the gateway and explicitly remove image limits before downgrade.")
    op.drop_constraint(_CHECK, _KEYS, type_="check", schema=SCHEMA)
    op.drop_column(_KEYS, "ipm_limit", schema=SCHEMA)
    op.drop_column(_DAILY, "image_spend", schema=SCHEMA)
