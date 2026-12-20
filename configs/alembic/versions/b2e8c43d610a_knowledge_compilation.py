"""Keep compilation templates, generated output and version history separate from source chunks."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "b2e8c43d610a"
down_revision = "fa7298cbe416"
branch_labels = None
depends_on = None
SCHEMA = "usr_ai"
KB = "t_ai_knowledgebases"
GROUP = "t_ai_compilation_template_groups"
ROWS = "t_ai_compilation_rows"
VERSIONS = "t_ai_compilation_versions"
TASKS = ("artifact", "skill")


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns(KB, schema=SCHEMA)}
    for task in TASKS:
        for name, field in (("id", sa.String(32)), ("finish_at", sa.DateTime())):
            column = f"{task}_task_{name}"
            if column not in columns:
                op.add_column(KB, sa.Column(column, field, nullable=True), schema=SCHEMA)
    if not inspector.has_table(GROUP, schema=SCHEMA):
        op.create_table(
            GROUP,
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("tenant_id", sa.String(32), nullable=False),
            sa.Column("name", sa.String(128), nullable=False),
            sa.Column("description", sa.String(1024), nullable=False),
            sa.Column("scope", sa.String(16), nullable=False),
            sa.Column("templates", JSONB(), nullable=False),
            *(sa.Column(f"{event}_{unit}", kind(), index=True) for event in ("create", "update") for unit, kind in (("date", sa.DateTime), ("time", sa.BigInteger))),
            sa.UniqueConstraint("tenant_id", "name", name="uq_compilation_group_name"),
            schema=SCHEMA,
        )
    if not inspector.has_table(ROWS, schema=SCHEMA):
        op.create_table(
            ROWS,
            sa.Column("tenant_id", sa.String(32), primary_key=True),
            sa.Column("kb_id", sa.String(32), sa.ForeignKey(f"{SCHEMA}.{KB}.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("id", sa.String(128), primary_key=True),
            sa.Column("domain", sa.String(16), nullable=False),
            sa.Column("doc_id", sa.String(32), nullable=False),
            sa.Column("kind", sa.String(64), nullable=False),
            sa.Column("payload", JSONB(), nullable=False),
            schema=SCHEMA,
        )
        op.create_index("ix_compilation_scope", ROWS, ["tenant_id", "kb_id", "domain", "doc_id"], schema=SCHEMA)
    if not inspector.has_table(VERSIONS, schema=SCHEMA):
        op.create_table(
            VERSIONS,
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("tenant_id", sa.String(32), nullable=False),
            sa.Column("kb_id", sa.String(32), sa.ForeignKey(f"{SCHEMA}.{KB}.id", ondelete="CASCADE"), nullable=False),
            sa.Column("file_id", sa.String(128), nullable=False),
            sa.Column("author_id", sa.String(32), nullable=False),
            sa.Column("message", sa.String(512), nullable=False),
            sa.Column("create_time", sa.BigInteger(), nullable=False),
            sa.Column("snapshot", JSONB(), nullable=False),
            schema=SCHEMA,
        )
        op.create_index("ix_compilation_version_file", VERSIONS, ["tenant_id", "kb_id", "file_id", "create_time"], schema=SCHEMA)


def downgrade() -> None:
    for table in (VERSIONS, ROWS, GROUP):
        op.drop_table(table, schema=SCHEMA)
    for task in TASKS:
        for suffix in ("id", "finish_at"):
            op.drop_column(KB, f"{task}_task_{suffix}", schema=SCHEMA)
