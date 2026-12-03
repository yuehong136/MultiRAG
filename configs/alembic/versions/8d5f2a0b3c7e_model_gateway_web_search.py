"""Let an owner name the search service behind the web searches the gateway runs for callers' models."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "8d5f2a0b3c7e"
down_revision: str | None = "7c4e1f9a2b6d"
branch_labels: str | None = None
depends_on: str | None = None
SCHEMA = "usr_ai"
TABLE = "t_ai_gateway_settings"
COLUMN = "web_search"


def upgrade() -> None:
    if COLUMN not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE, schema=SCHEMA)}:
        op.add_column(TABLE, sa.Column(COLUMN, JSONB(), nullable=True), schema=SCHEMA)


def downgrade() -> None:
    op.drop_column(TABLE, COLUMN, schema=SCHEMA)
