"""Move effective compilation and RAPTOR settings to their direct fields.

Only keys consumed by the previous application are promoted. Unrelated plugin
data must not become executable parser options merely because it was stored in
the same object. Empty envelopes are removed.
"""

from collections.abc import Iterator

import sqlalchemy as sa
from alembic import op

revision = "1af397d0be25"
down_revision = "7d9a219c64be"
branch_labels = None
depends_on = None


def _tables() -> Iterator[str]:
    inspector = sa.inspect(op.get_bind())
    for table in ("t_ai_knowledgebases", "t_ai_documents"):
        if inspector.has_table(table, schema="usr_ai") and any(column["name"] == "parser_config" for column in inspector.get_columns(table, schema="usr_ai")):
            yield f"usr_ai.{table}"


def upgrade() -> None:
    # The previous runner read the nested method before defaults filled by
    # the creation DTO. For group IDs an explicit root selection always won,
    # including an empty array. Move values in JSONB without Python rounding.
    for table in _tables():
        op.execute(
            sa.text(f"""
            WITH source AS (
                SELECT id, parser_config AS cfg,
                       parser_config->'ext' AS groups,
                       parser_config->'raptor' AS tree,
                       parser_config #> '{{raptor,ext}}' AS methods
                  FROM {table}
                 WHERE jsonb_typeof(parser_config)='object'
                   AND (parser_config ? 'ext' OR parser_config->'raptor' ? 'ext')
            ), moved AS (
                SELECT id, cfg,
                    CASE WHEN jsonb_typeof(groups)='object' THEN
                        (CASE WHEN groups ? 'compilation_template_group_id' THEN
                            jsonb_build_object('compilation_template_group_id', groups->'compilation_template_group_id')
                          ELSE '{{}}'::jsonb END) ||
                        (CASE WHEN groups - 'compilation_template_group_id' = '{{}}'::jsonb THEN cfg - 'ext'
                              ELSE cfg #- '{{ext,compilation_template_group_id}}' END)
                    WHEN groups='null'::jsonb THEN cfg - 'ext'
                    ELSE cfg END AS base,
                    CASE WHEN jsonb_typeof(methods)='object' THEN
                        (CASE WHEN methods - ARRAY['tree_builder','clustering_method','psi_exact_max_leaves','psi_bucket_size']='{{}}'::jsonb
                            THEN tree - 'ext'
                            ELSE jsonb_set(tree,'{{ext}}',methods - ARRAY['tree_builder','clustering_method','psi_exact_max_leaves','psi_bucket_size']) END)
                        || COALESCE((SELECT jsonb_object_agg(key,value) FROM jsonb_each(methods)
                                      WHERE key IN ('tree_builder','clustering_method','psi_exact_max_leaves','psi_bucket_size')
                                        AND value NOT IN ('null'::jsonb,'""'::jsonb)), '{{}}'::jsonb)
                    WHEN methods='null'::jsonb THEN tree - 'ext'
                    END AS settings
                FROM source
            ), output AS (
                SELECT id, cfg, CASE WHEN settings IS NULL THEN base ELSE jsonb_set(base, '{{raptor}}', settings) END AS updated
                  FROM moved
            )
            UPDATE {table} t SET parser_config=o.updated
              FROM output o WHERE t.id=o.id AND o.cfg IS DISTINCT FROM o.updated
            """)
        )


def downgrade() -> None:
    # The old runner understood direct groups and methods but read PSI limits
    # only from the nested object. Restore that storage shape on rollback.
    for table in _tables():
        op.execute(
            sa.text(f"""
            UPDATE {table}
               SET parser_config=jsonb_set(parser_config,'{{raptor}}',
                   ((parser_config->'raptor') - ARRAY['psi_exact_max_leaves','psi_bucket_size']) ||
                   jsonb_build_object('ext',
                       COALESCE(NULLIF(parser_config #> '{{raptor,ext}}','null'::jsonb),'{{}}'::jsonb) ||
                       (SELECT jsonb_object_agg(key,value) FROM jsonb_each(parser_config->'raptor')
                          WHERE key IN ('psi_exact_max_leaves','psi_bucket_size'))))
             WHERE jsonb_typeof(parser_config->'raptor')='object'
               AND (parser_config->'raptor') ?| ARRAY['psi_exact_max_leaves','psi_bucket_size']
            """)
        )
