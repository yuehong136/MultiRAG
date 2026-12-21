"""Project direction: new, private receipts. No rewrite of saved cuts, skills or trials."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "b327cd6f8ea4"
down_revision = "93f27af5d1bc"
branch_labels = None
depends_on = None
_TABLE = "t_ai_studio_mission"
_SCHEMA = "usr_ai"


def upgrade() -> None:
    db = op.get_bind()
    if not sa.inspect(db).has_table(_TABLE, schema=_SCHEMA):
        op.create_table(
            _TABLE,
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("tenant_id", sa.String(32), nullable=False),
            sa.Column("owner_id", sa.String(32), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("request_id", sa.String(96), nullable=False),
            sa.Column("fingerprint", sa.String(64), nullable=False),
            sa.Column("project_id", sa.String(32), sa.ForeignKey("usr_ai.t_ai_studio_project.id"), nullable=False),
            sa.Column("revision_id", sa.String(32), sa.ForeignKey("usr_ai.t_ai_studio_revision.id"), nullable=False),
            sa.Column("parent_id", sa.String(32)),
            sa.Column("model_id", sa.String(32)),
            sa.Column("kind", sa.String(12), nullable=False),
            sa.Column("state", sa.String(16), nullable=False),
            sa.Column("epoch", sa.Integer(), nullable=False),
            sa.Column("due_at", sa.DateTime(timezone=True)),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("lease", sa.String(32)),
            sa.Column("scope", JSONB(), nullable=False),
            sa.Column("receipt", JSONB(), nullable=False),
            sa.UniqueConstraint("project_id", "request_id", name="uq_studio_mission_request"),
            sa.CheckConstraint("kind IN ('plan','batch') AND epoch >= 0", name="ck_studio_mission_kind"),
            sa.CheckConstraint(
                "state IN ('queued','running','sending','ready','pausing','paused','stopping','stopped','failed','uncertain','complete','partial')",
                name="ck_studio_mission_state",
            ),
            schema=_SCHEMA,
        )
    indexes = {i["name"] for i in sa.inspect(db).get_indexes(_TABLE, schema=_SCHEMA)}
    if "ix_studio_mission_recent" not in indexes:
        op.create_index("ix_studio_mission_recent", _TABLE, ["project_id", "created_at", "id"], schema=_SCHEMA)
    if "ix_studio_mission_live" not in indexes:
        op.create_index("ix_studio_mission_live", _TABLE, ["tenant_id", "state", "due_at"], schema=_SCHEMA, postgresql_where=sa.text("state IN ('queued','running','sending','pausing','stopping')"))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT 1 FROM usr_ai.t_ai_studio_mission)")):
        raise RuntimeError("Studio mission receipts exist. Retain the table.")
    op.drop_table(_TABLE, schema=_SCHEMA)
