"""Check the old effective configuration over upgrade, rollback and re-upgrade."""

from pathlib import Path
from typing import Any

from alembic import command
from sqlalchemy import text
from sqlalchemy.orm import Session

from api.db.db_models import Document, Knowledgebase
from tests.support.database import _alembic_config, scratch_database


def test_dataset_settings_migration(tmp_path: Path) -> None:
    cfg = _alembic_config()
    group = "compilation_template_group_id"
    settings = {"tree_builder": "psi", "clustering_method": "ahc", "psi_exact_max_leaves": 4096, "psi_bucket_size": 16}
    plugin = {"private": {"unknown": [0, False, 2**57]}}
    old = {
        "k": {"ext": {group: ["one", "two"]}, "raptor": {"tree_builder": "raptor", "clustering_method": "gmm", "scope": "dataset", "ext": settings}},
        "d": {group: [], "ext": {group: ["ignored"]}, "raptor": {"use_raptor": False, "ext": {"tree_builder": "psi", "psi_bucket_size": 32}}},
        "other": {"ext": {}, "raptor": {"ext": None, "tree_builder": "psi"}, "Parser": {"ext": {"pdf": True}}},
        "plugin": {"ext": {**plugin, group: ["valid"]}, "raptor": {"ext": {**plugin, "clustering_method": "ahc"}}},
        "unchanged": {"raptor": {"clustering_method": "ahc", "threshold": 0.0}, "pages": [[1, 52]]},
    }
    expected = {
        "k": {group: ["one", "two"], "raptor": {**settings, "scope": "dataset"}},
        "d": {group: [], "raptor": {"use_raptor": False, "tree_builder": "psi", "psi_bucket_size": 32}},
        "other": {"raptor": {"tree_builder": "psi"}, "Parser": {"ext": {"pdf": True}}},
        "plugin": {group: ["valid"], "ext": plugin, "raptor": {"clustering_method": "ahc", "ext": plugin}},
        "unchanged": old["unchanged"],
    }
    previous = "7d9a219c64be"
    revision = "1af397d0be25"
    with scratch_database(tmp_path) as engine:

        def migrate(up: bool) -> None:
            with engine.begin() as conn:
                cfg.attributes["connection"] = conn
                if up:
                    command.upgrade(cfg, revision)
                else:
                    command.downgrade(cfg, previous)

        def read() -> dict[str, Any]:
            with engine.connect() as conn:
                return dict(
                    conn.execute(
                        text("""
                    SELECT id, parser_config FROM usr_ai.t_ai_knowledgebases
                    UNION ALL SELECT id, parser_config FROM usr_ai.t_ai_documents
                """)
                    )
                    .tuples()
                    .all()
                )

        migrate(False)
        with Session(engine) as db:
            for key, value in old.items():
                if key != "d":
                    db.add(Knowledgebase(id=key, name=key, tenant_id=key, created_by=key, embd_id="model", parser_config=value))
            db.flush()
            db.add(Document(id="d", kb_id="k", created_by="k", name="snapshot", type="txt", parser_id="naive", parser_config=old["d"]))
            db.commit()
        assert read() == old
        migrate(True)
        assert read() == expected
        migrate(False)
        restored = read()
        assert restored["k"]["raptor"]["ext"] == {"psi_bucket_size": 16, "psi_exact_max_leaves": 4096}
        assert restored["k"]["raptor"]["tree_builder"] == "psi" and restored["k"][group] == ["one", "two"]
        assert restored["d"]["raptor"]["ext"] == {"psi_bucket_size": 32} and restored["d"][group] == []
        migrate(True)
        assert read() == expected
