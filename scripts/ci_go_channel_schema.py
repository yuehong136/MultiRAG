"""Export the Python-owned PostgreSQL schema exercised by the Go Channel DAO and service."""

import argparse
from pathlib import Path
from typing import Any

from sqlalchemy import Table, create_mock_engine
from sqlalchemy.schema import CreateSchema, ExecutableDDLElement

from api.db.db_models import ChannelBinding, ChannelSecret, ChatChannel, Dialog, IdentityProviderChannelLink, UserTenant


def write_channel_schema(path: Path) -> None:
    metadata = ChatChannel.metadata
    # The service checks tenant membership, which has no foreign key from the channel tables.
    models = (ChatChannel, ChannelSecret, ChannelBinding, IdentityProviderChannelLink, Dialog, UserTenant)
    pending = [metadata.tables[f"usr_ai.{model.__tablename__}"] for model in models]
    tables: set[Table] = set()
    while pending:
        table = pending.pop()
        if table not in tables:
            tables.add(table)
            pending.extend(key.column.table for key in table.foreign_keys)

    statements: list[str] = []

    def collect(ddl: ExecutableDDLElement, *_args: Any, **_kwargs: Any) -> None:
        statements.append(str(ddl.compile(dialect=engine.dialect)).strip() + ";")

    engine = create_mock_engine("postgresql+psycopg://", collect)
    engine.execute(CreateSchema("usr_ai"))
    metadata.create_all(engine, tables=sorted(tables, key=lambda table: table.fullname), checkfirst=False)
    path.write_text("\n\n".join(statements) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    write_channel_schema(parser.parse_args().output)
