"""Read the physical schema of a test database in one pass per schema."""

from typing import Any

import sqlalchemy as sa


def physical_tables(connection: sa.Connection) -> dict[tuple[str, str], dict[str, Any]]:
    """Columns, keys and indexes of every table, by (schema, table) in name order.

    Asking for one table at a time takes several catalog queries for each of more
    than 160 tables.
    """
    tables = connection.execute(sa.text("SELECT schemaname, tablename FROM pg_tables WHERE schemaname NOT IN ('pg_catalog', 'information_schema') ORDER BY schemaname, tablename")).all()
    inspector = sa.inspect(connection)
    result: dict[tuple[str, str], dict[str, Any]] = {}
    for schema in sorted({schema for schema, _ in tables}):
        columns = inspector.get_multi_columns(schema=schema)
        primary_keys = inspector.get_multi_pk_constraint(schema=schema)
        foreign_keys = inspector.get_multi_foreign_keys(schema=schema)
        indexes = inspector.get_multi_indexes(schema=schema)
        for key in ((owner, table) for owner, table in tables if owner == schema):
            result[key] = {
                "columns": [{**column, "type": str(column["type"])} for column in columns[key]],
                "primary_key": primary_keys[key],
                "foreign_keys": foreign_keys[key],
                "indexes": indexes[key],
            }
    return result


def physical_database(connection: sa.Connection) -> dict[str, dict[str, Any]]:
    """The physical schema and every row, with the transaction that wrote it."""
    quote = connection.dialect.identifier_preparer
    result = {}
    for (schema, table), description in physical_tables(connection).items():
        name = quote.quote_schema(schema) + "." + quote.quote(table)
        rows = connection.execute(sa.text(f"SELECT t.*, xmin::text AS _xmin FROM {name} t ORDER BY to_jsonb(t)::text")).mappings()
        result[name] = {**description, "rows": [dict(row) for row in rows]}
    return result
