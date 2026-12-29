"""Drop the source recovery table; failed writes now remove their own chunks.

Remaining rows only described how to undo a batch of a parse that already
failed, and parsing the document again replaces those chunks.
"""

import sqlalchemy as sa
from alembic import op

revision = "5c1e8a7d3f20"
down_revision = "94ed7d91bd2c"
branch_labels = None
depends_on = None

_TABLE = "t_document_source_recovery"
_STAMPS = (("create_date", sa.DateTime), ("update_date", sa.DateTime), ("create_time", sa.BigInteger), ("update_time", sa.BigInteger))


def upgrade() -> None:
    op.drop_table(_TABLE, schema="usr_ai", if_exists=True)


def downgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.String(32), primary_key=True, nullable=False),
        sa.Column("document_id", sa.String(32), nullable=False),
        sa.Column("task_id", sa.String(32), nullable=False),
        sa.Column("wire", sa.Text, nullable=False),
        *(sa.Column(name, datatype, nullable=True, index=True) for name, datatype in _STAMPS),
        sa.UniqueConstraint("document_id", "task_id", name="uq_document_source_recovery_task"),
        schema="usr_ai",
    )
