"""Let an owner say which model a name that is none of theirs stands for."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "6a82c0ec4139"
down_revision: str | None = "5f71b9db3028"
branch_labels: str | None = None
depends_on: str | None = None
SCHEMA = "usr_ai"
TABLE = "t_ai_gateway_settings"
COLUMN = "model_routes"


def upgrade() -> None:
    if COLUMN not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE, schema=SCHEMA)}:
        op.add_column(TABLE, sa.Column(COLUMN, JSONB(), nullable=True), schema=SCHEMA)


def downgrade() -> None:
    op.drop_column(TABLE, COLUMN, schema=SCHEMA)
