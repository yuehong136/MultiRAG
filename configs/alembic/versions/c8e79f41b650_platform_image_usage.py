"""Record platform image usage independently of gateway calls.

Revision ID: c8e79f41b650
Revises: c7e9b1d3f5a7
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "c8e79f41b650"
down_revision: str = "c7e9b1d3f5a7"
branch_labels: str | None = None
depends_on: str | None = None
SCHEMA = "usr_ai"


def _table() -> sa.Table:
    return sa.Table(
        "t_ai_platform_image_usage",
        sa.MetaData(schema=SCHEMA),
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("tenant_id", sa.String(32), nullable=False),
        sa.Column("actor_id", sa.String(32)),
        sa.Column("agent_id", sa.String(32)),
        sa.Column("run_id", sa.String(128)),
        sa.Column("tool_call_id", sa.String(255)),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("operation", sa.String(16), nullable=False),
        sa.Column("model_id", sa.String(32)),
        sa.Column("provider", sa.String(128), nullable=False),
        sa.Column("model_name", sa.String(255), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("duration_ms", sa.BigInteger(), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("input_images", sa.Integer(), nullable=False),
        sa.Column("generated_images", sa.Integer(), nullable=False),
        sa.Column("total_tokens", sa.BigInteger()),
        sa.Column("usage_details", JSONB(), nullable=False),
        sa.Column("cost_usd", sa.Numeric(20, 10)),
        sa.Column("price_source", sa.String(32)),
        sa.Index("ix_platform_image_usage_tenant_actor_time", "tenant_id", "actor_id", "started_at"),
        sa.Index("ix_platform_image_usage_tenant_time", "tenant_id", "started_at"),
    )


def upgrade() -> None:
    # Fresh installations already have the table from ORM bootstrap.
    _table().create(op.get_bind(), checkfirst=True)


def downgrade() -> None:
    bind = op.get_bind()
    table = _table()
    if not sa.inspect(bind).has_table(table.name, schema=SCHEMA):
        return
    op.execute(sa.text(f'LOCK TABLE "{SCHEMA}".{table.name} IN ACCESS EXCLUSIVE MODE'))
    if bind.scalar(sa.select(sa.exists().select_from(table))):
        raise RuntimeError("Export and explicitly clear platform image usage before downgrade.")
    table.drop(bind)
