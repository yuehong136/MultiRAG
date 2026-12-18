"""Private image generations, chat provenance and idempotent submission."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "b397daf04162"
down_revision: str = "a63f1c2d9e80"
branch_labels: str | None = None
depends_on: str | None = None
_SCHEMA = "usr_ai"
_NAME = "t_ai_image_batches"


def upgrade() -> None:
    # Fresh installations create current metadata before replaying revisions.
    if sa.inspect(op.get_bind()).has_table(_NAME, schema=_SCHEMA):
        return
    op.create_table(
        _NAME,
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("tenant_id", sa.String(32), nullable=False),
        sa.Column("owner_id", sa.String(32), nullable=False),
        sa.Column("request_id", sa.String(96), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("saved", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("error_code", sa.String(64)),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("chat_id", sa.String(32)),
        sa.Column("session_id", sa.String(32)),
        sa.Column("model_id", sa.String(32), nullable=False),
        sa.Column("model_name", sa.String(255), nullable=False),
        sa.Column("provider", sa.String(128), nullable=False),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("params", JSONB(), nullable=False),
        sa.Column("input_ids", JSONB(), nullable=False),
        sa.Column("mask_file_id", sa.String(32)),
        sa.Column("images", JSONB(), nullable=False),
        sa.UniqueConstraint("tenant_id", "owner_id", "request_id", name="uq_image_batch_request"),
        sa.CheckConstraint("state IN ('queued','running','succeeded','failed','unknown','removed')", name="ck_image_batch_state"),
        schema=_SCHEMA,
    )
    op.create_index("ix_image_batch_gallery", _NAME, ["tenant_id", "owner_id", "created_at", "id"], schema=_SCHEMA)
    op.create_index("ix_image_batch_session", _NAME, ["session_id"], schema=_SCHEMA)


def downgrade() -> None:
    op.execute(sa.text(f'LOCK TABLE "{_SCHEMA}".{_NAME} IN ACCESS EXCLUSIVE MODE'))
    if op.get_bind().scalar(sa.select(sa.exists().select_from(sa.table(_NAME, schema=_SCHEMA)))):
        raise RuntimeError("Export and explicitly clear image batches before downgrade.")
    op.drop_table(_NAME, schema=_SCHEMA)
