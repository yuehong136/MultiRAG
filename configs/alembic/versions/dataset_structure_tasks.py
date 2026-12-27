"""Keep each dataset structure build independent of document graphs and Wiki."""

import sqlalchemy as sa
from alembic import op

revision = "94ed7d91bd2c"
down_revision = "03fce6b2d975"
branch_labels = None
depends_on = None

_TABLE = "t_ai_knowledgebases"
_TYPES = ("structure_graph", "structure_mindmap", "timeline", "session_graph", "session_essence", "structure")


def upgrade() -> None:
    schema = sa.inspect(op.get_bind())
    if not schema.has_table(_TABLE, schema="usr_ai"):
        return  # Bootstrap creates absent tables from the current metadata.
    columns = {column["name"] for column in schema.get_columns(_TABLE, schema="usr_ai")}
    for kind in _TYPES:
        for suffix, datatype in (("id", sa.String(32)), ("finish_at", sa.DateTime())):
            name = f"{kind}_task_{suffix}"
            if name not in columns:
                op.add_column(_TABLE, sa.Column(name, datatype, nullable=True), schema="usr_ai")


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(_TABLE, schema="usr_ai"):
        for kind in _TYPES:
            for suffix in ("id", "finish_at"):
                op.drop_column(_TABLE, f"{kind}_task_{suffix}", schema="usr_ai")
