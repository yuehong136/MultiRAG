"""A key's quota names its unit: tokens, or US dollars of what the calls cost.

An entry of a key's quotas was ``{"window", "tokens"}``. It becomes
``{"window", "unit", "limit"}``, where ``unit`` is ``tokens`` or ``usd``; the
quotas keys hold are all of tokens and stay what they were.
"""

from alembic import op

revision: str = "9f6a3c1d7e2b"
down_revision: str | None = "8d5f2a0b3c7e"
branch_labels: str | None = None
depends_on: str | None = None
SCHEMA = "usr_ai"
TABLE = "t_ai_gateway_keys"


def _qualified() -> str:
    return f"{SCHEMA}.{TABLE}"


def upgrade() -> None:
    # An entry that already names its unit is left alone, so running this twice changes nothing.
    op.execute(
        f"UPDATE {_qualified()} SET quotas = ("
        "SELECT COALESCE(jsonb_agg(CASE WHEN item.value->'unit' IS NULL AND item.value->'tokens' IS NOT NULL "
        "THEN jsonb_build_object('window', item.value->'window', 'unit', 'tokens', 'limit', item.value->'tokens') ELSE item.value END ORDER BY item.position), '[]'::jsonb) "
        "FROM jsonb_array_elements(quotas) WITH ORDINALITY AS item(value, position)) "
        "WHERE jsonb_typeof(quotas) = 'array' AND quotas <> '[]'::jsonb"
    )


def downgrade() -> None:
    # The older shape has token quotas only: a key's budgets are lost.
    op.execute(
        f"UPDATE {_qualified()} SET quotas = ("
        "SELECT COALESCE(jsonb_agg(jsonb_build_object('window', item.value->'window', 'tokens', item.value->'limit') ORDER BY item.position), '[]'::jsonb) "
        "FROM jsonb_array_elements(quotas) WITH ORDINALITY AS item(value, position) WHERE item.value->>'unit' = 'tokens') "
        "WHERE jsonb_typeof(quotas) = 'array' AND quotas <> '[]'::jsonb"
    )
