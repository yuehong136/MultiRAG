"""Collaborative checkout, version-bound reviews and scoped review passes."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "74b2198fe4a6"
down_revision = "3bae91fc2017"
branch_labels = None
depends_on = None
_SCHEMA = "usr_ai"


def _identity() -> list[sa.Column]:
    return [
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("tenant_id", sa.String(32), nullable=False),
        sa.Column("owner_id", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("request_id", sa.String(96), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("project_id", sa.String(32), sa.ForeignKey("usr_ai.t_ai_studio_project.id"), nullable=False),
        sa.Column("branch_id", sa.String(32), sa.ForeignKey("usr_ai.t_ai_studio_branch.id"), nullable=False),
    ]


def upgrade() -> None:
    db = op.get_bind()
    inspect = sa.inspect(db)
    if not inspect.has_table("t_ai_studio_member", schema=_SCHEMA):
        op.create_table(
            "t_ai_studio_member",
            *_identity(),
            sa.Column("user_id", sa.String(32), nullable=False),
            sa.Column("membership_id", sa.String(128), nullable=False),
            sa.Column("role", sa.String(16), nullable=False),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("branch_id", "request_id", name="uq_studio_member_request"),
            sa.CheckConstraint("role IN ('editor','reviewer','approver') AND user_id <> owner_id", name="ck_studio_member_role"),
            schema=_SCHEMA,
        )
    if not inspect.has_table("t_ai_studio_checkout", schema=_SCHEMA):
        op.create_table(
            "t_ai_studio_checkout",
            *_identity(),
            sa.Column("holder_id", sa.String(32), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("branch_id", name="uq_studio_checkout_branch"),
            schema=_SCHEMA,
        )
    if not inspect.has_table("t_ai_studio_review", schema=_SCHEMA):
        op.create_table(
            "t_ai_studio_review",
            *_identity(),
            sa.Column("revision_id", sa.String(32), sa.ForeignKey("usr_ai.t_ai_studio_revision.id"), nullable=False),
            sa.Column("media_id", sa.String(32), nullable=False),
            sa.Column("kind", sa.String(16), nullable=False),
            sa.Column("title", sa.String(120), nullable=False),
            sa.Column("state", sa.String(16), nullable=False),
            sa.Column("serial", sa.Integer, nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("manifest", JSONB, nullable=False),
            sa.Column("decisions", JSONB, nullable=False),
            sa.UniqueConstraint("branch_id", "request_id", name="uq_studio_review_request"),
            sa.UniqueConstraint("revision_id", "media_id", name="uq_studio_review_version"),
            sa.CheckConstraint("state IN ('open','changes','approved','published') AND serial > 0", name="ck_studio_review_state"),
            sa.CheckConstraint("kind IN ('review','board')", name="ck_studio_review_kind"),
            schema=_SCHEMA,
        )
    if not inspect.has_table("t_ai_studio_review_pass", schema=_SCHEMA):
        op.create_table(
            "t_ai_studio_review_pass",
            *_identity(),
            sa.Column("review_id", sa.String(32), sa.ForeignKey("usr_ai.t_ai_studio_review.id"), nullable=False),
            sa.Column("title", sa.String(80), nullable=False),
            sa.Column("feedback", sa.Boolean, nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("review_id", "request_id", name="uq_studio_pass_request"),
            sa.CheckConstraint("expires_at > created_at", name="ck_studio_pass_window"),
            schema=_SCHEMA,
        )
    if not inspect.has_table("t_ai_studio_review_note", schema=_SCHEMA):
        op.create_table(
            "t_ai_studio_review_note",
            *_identity(),
            sa.Column("review_id", sa.String(32), sa.ForeignKey("usr_ai.t_ai_studio_review.id"), nullable=False),
            sa.Column("pass_id", sa.String(32), sa.ForeignKey("usr_ai.t_ai_studio_review_pass.id"), nullable=True),
            sa.Column("thread_id", sa.String(32), sa.ForeignKey("usr_ai.t_ai_studio_review_note.id"), nullable=True),
            sa.Column("actor", sa.String(40), nullable=False),
            sa.Column("author", sa.String(100), nullable=False),
            sa.Column("start_frame", sa.Integer, nullable=False),
            sa.Column("end_frame", sa.Integer, nullable=False),
            sa.Column("body", sa.String(2000), nullable=False),
            sa.Column("drawing", JSONB, nullable=False),
            sa.Column("blocking", sa.Boolean, nullable=False),
            sa.Column("resolved_by", sa.String(32), nullable=True),
            sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("review_id", "actor", "request_id", name="uq_studio_note_request"),
            sa.CheckConstraint("start_frame >= 0 AND end_frame > start_frame", name="ck_studio_note_range"),
            schema=_SCHEMA,
        )
    if "uq_studio_member_current" not in {i["name"] for i in inspect.get_indexes("t_ai_studio_member", schema=_SCHEMA)}:
        op.create_index("uq_studio_member_current", "t_ai_studio_member", ["branch_id", "user_id"], schema=_SCHEMA, unique=True, postgresql_where=sa.text("revoked_at IS NULL"))
    if "ix_studio_member_inbox" not in {i["name"] for i in inspect.get_indexes("t_ai_studio_member", schema=_SCHEMA)}:
        op.create_index("ix_studio_member_inbox", "t_ai_studio_member", ["user_id", "tenant_id", "revoked_at"], schema=_SCHEMA)
    if "ix_studio_review_recent" not in {i["name"] for i in inspect.get_indexes("t_ai_studio_review", schema=_SCHEMA)}:
        op.create_index("ix_studio_review_recent", "t_ai_studio_review", ["branch_id", "updated_at", "id"], schema=_SCHEMA)
    if "ix_studio_note_thread" not in {i["name"] for i in inspect.get_indexes("t_ai_studio_review_note", schema=_SCHEMA)}:
        op.create_index("ix_studio_note_thread", "t_ai_studio_review_note", ["review_id", "thread_id", "created_at"], schema=_SCHEMA)


def downgrade() -> None:
    tables = ("t_ai_studio_review_note", "t_ai_studio_review_pass", "t_ai_studio_review", "t_ai_studio_checkout", "t_ai_studio_member")
    db = op.get_bind()
    for name in tables:
        if db.scalar(sa.text("SELECT EXISTS(SELECT 1 FROM usr_ai." + name + ")")):
            raise RuntimeError("Studio collaboration records exist. Retain all five tables.")
    for name in tables:
        op.drop_table(name, schema=_SCHEMA)
