"""Rename Wiki jobs, templates and SQL manifests without rewriting immutable index parts.

Drain bound jobs before migrating. An in-flight queue message carries the old
task type and source digest and cannot be changed by a PostgreSQL transaction.
"""

import sqlalchemy as sa
from alembic import op

revision = "7d9a219c64be"
down_revision = "5c1e8a7d3f20"
branch_labels = None
depends_on = None

_SCHEMA = "usr_ai"
_KB = "t_ai_knowledgebases"


def _rename(old: str, new: str, old_template: str, new_template: str) -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    tables = set(inspector.get_table_names(schema=_SCHEMA))
    if _KB in tables:
        columns = {column["name"] for column in inspector.get_columns(_KB, schema=_SCHEMA)}
        if "t_ai_tasks" in tables and f"{old}_task_id" in columns:
            pending = conn.scalar(
                sa.text(
                    f"""SELECT EXISTS (
                        SELECT 1 FROM usr_ai.t_ai_tasks t
                        JOIN usr_ai.t_ai_knowledgebases k ON k.{old}_task_id = t.id
                        WHERE t.task_type = :old AND t.progress >= 0 AND t.progress < 1
                    )"""
                ),
                {"old": old},
            )
            if pending:
                raise RuntimeError("Finish or cancel active Wiki jobs before migrating")
        for suffix in ("id", "finish_at"):
            column = f"{old}_task_{suffix}"
            if column in columns:
                op.alter_column(_KB, column, new_column_name=f"{new}_task_{suffix}", schema=_SCHEMA)

    if "t_ai_tasks" in tables:
        conn.execute(sa.text("UPDATE usr_ai.t_ai_tasks SET task_type = :new WHERE task_type = :old"), {"old": old, "new": new})
    if "t_pipeline_operation_log" in tables:
        conn.execute(sa.text("UPDATE usr_ai.t_pipeline_operation_log SET task_type = :new WHERE task_type = :old"), {"old": old.title(), "new": new.title()})

    if "t_ai_compilation_template_groups" in tables:
        conn.execute(
            sa.text(
                """UPDATE usr_ai.t_ai_compilation_template_groups g
                   SET templates = (
                       SELECT jsonb_agg(
                           CASE WHEN child->>'kind' = :old THEN
                               CASE WHEN child->'config'->>'kind' = :old THEN
                                   jsonb_set(child, '{config,kind}', to_jsonb(CAST(:new AS text)))
                               ELSE child END || jsonb_build_object('kind', CAST(:new AS text))
                           ELSE child END ORDER BY position)
                       FROM jsonb_array_elements(g.templates) WITH ORDINALITY AS t(child, position)
                   )
                   WHERE templates @> jsonb_build_array(jsonb_build_object('kind', CAST(:old AS text)))"""
            ),
            {"old": old_template, "new": new_template},
        )

    # Session graphs can publish an identically named page in the structure
    # domain. Only Wiki owns these rows and their mutable source bindings.
    if "t_ai_compilation_rows" in tables:
        conn.execute(
            sa.text(
                """UPDATE usr_ai.t_ai_compilation_rows
                   SET domain = :new,
                       kind = replace(kind, :old_prefix, :new_prefix),
                       payload = CASE WHEN payload ? :old_slug THEN
                           (payload - CAST(:old_slug AS text)) || jsonb_build_object(CAST(:new_slug AS text), payload->CAST(:old_slug AS text))
                       ELSE payload END ||
                       CASE WHEN payload ? 'compile_kwd' THEN
                           jsonb_build_object('compile_kwd', replace(payload->>'compile_kwd', :old_prefix, :new_prefix))
                       ELSE '{}'::jsonb END
                   WHERE domain = :old"""
            ),
            {"old": old, "new": new, "old_prefix": f"{old}_", "new_prefix": f"{new}_", "old_slug": f"{old}_slug_kwd", "new_slug": f"{new}_slug_kwd"},
        )


def upgrade() -> None:
    _rename("artifact", "wiki", "artifacts", "wiki")


def downgrade() -> None:
    _rename("wiki", "artifact", "wiki", "artifacts")
