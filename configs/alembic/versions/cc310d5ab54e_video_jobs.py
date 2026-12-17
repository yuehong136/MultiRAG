"""Persist asynchronous video operations without credentials or upstream download links."""

import sqlalchemy as sa
from alembic import op

revision: str = "cc310d5ab54e"
down_revision: str = "b397daf04162"
branch_labels: str | None = None
depends_on: str | None = None
_SCHEMA = "usr_ai"
_NAME = "t_ai_video_jobs"


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(_NAME, schema=_SCHEMA):
        return
    op.create_table(
        _NAME,
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("tenant_id", sa.String(32), nullable=False),
        sa.Column("scope", sa.String(16), nullable=False),
        sa.Column("owner_id", sa.String(32), nullable=False),
        sa.Column("key_name", sa.String(255)),
        sa.Column("request_id", sa.String(96), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("error_code", sa.String(64)),
        sa.Column("prompt", sa.Text()),
        sa.Column("frame_id", sa.String(32)),
        sa.Column("model_id", sa.String(32), nullable=False),
        sa.Column("provider", sa.String(128), nullable=False),
        sa.Column("model_name", sa.String(255), nullable=False),
        sa.Column("call_name", sa.String(512), nullable=False),
        sa.Column("seconds", sa.Integer(), nullable=False),
        sa.Column("size", sa.String(16), nullable=False),
        sa.Column("upstream_id", sa.String(512)),
        sa.Column("next_poll_at", sa.DateTime(timezone=True)),
        sa.Column("lease_id", sa.String(32)),
        sa.Column("retries", sa.Integer(), nullable=False),
        sa.Column("storage_id", sa.String(32)),
        sa.Column("content_size", sa.BigInteger()),
        sa.Column("total_tokens", sa.BigInteger()),
        sa.Column("token_rate", sa.Numeric(24, 10)),
        sa.Column("cost_usd", sa.Numeric(24, 10)),
        sa.Column("settled_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("tenant_id", "scope", "owner_id", "request_id", name="uq_video_job_request"),
        sa.CheckConstraint("scope IN ('gateway','platform')", name="ck_video_job_scope"),
        schema=_SCHEMA,
    )
    op.create_index("ix_video_jobs_due", _NAME, ["scope", "next_poll_at"], schema=_SCHEMA)
    op.create_index("ix_video_jobs_owner", _NAME, ["tenant_id", "scope", "owner_id", "created_at", "id"], schema=_SCHEMA)


def downgrade() -> None:
    op.execute(sa.text(f'LOCK TABLE "{_SCHEMA}".{_NAME} IN ACCESS EXCLUSIVE MODE'))
    if op.get_bind().scalar(sa.select(sa.exists().select_from(sa.table(_NAME, schema=_SCHEMA)))):
        raise RuntimeError("Reconcile and explicitly clear video jobs before downgrade.")
    op.drop_table(_NAME, schema=_SCHEMA)
