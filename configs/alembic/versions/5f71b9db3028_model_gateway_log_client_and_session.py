"""Record which client made a gateway call and the session it belongs to."""

import sqlalchemy as sa
from alembic import op

revision: str = "5f71b9db3028"
down_revision: str | None = "4e60a8ca2f17"
branch_labels: str | None = None
depends_on: str | None = None
SCHEMA = "usr_ai"
TABLE = "t_ai_gateway_request_logs"
INDEX = "ix_gateway_request_logs_session_started"
COLUMNS = (("client", sa.String(64)), ("client_version", sa.String(32)), ("session_id", sa.String(64)))


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    present = {column["name"] for column in inspector.get_columns(TABLE, schema=SCHEMA)}
    for name, kind in COLUMNS:
        if name not in present:
            op.add_column(TABLE, sa.Column(name, kind, nullable=True), schema=SCHEMA)
    if INDEX not in {index["name"] for index in inspector.get_indexes(TABLE, schema=SCHEMA)}:
        op.create_index(INDEX, TABLE, ["session_id", "started_at"], schema=SCHEMA, postgresql_where=sa.text("session_id IS NOT NULL"))


def downgrade() -> None:
    op.drop_index(INDEX, table_name=TABLE, schema=SCHEMA)
    for name, _kind in COLUMNS:
        op.drop_column(TABLE, name, schema=SCHEMA)
