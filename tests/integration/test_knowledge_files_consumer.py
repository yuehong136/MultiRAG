"""Verify the existing-file picker against the authenticated file and document APIs."""

import json
import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from api.apps.services import file_api_service, file_convert_service
from api.db.db_models import Document, File, File2Document
from tests.support.dataset_search_http import search_api as search_api
from tests.support.runtime_upload import runtime_upload_api as runtime_upload_api
from tests.support.web_consumer import tsx_runner


@pytest.mark.external_consumer
def test_link_and_move_existing_file(search_api: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    env = search_api
    root = Path(os.environ["WEB_DATASET_CHECKOUT"])
    owner, dataset = env["owners"][0], env["dataset"]

    @contextmanager
    def scratch() -> Iterator[Session]:
        with Session(env["engine"]) as db:
            yield db

    monkeypatch.setattr(file_api_service, "db_connection", scratch)
    monkeypatch.setattr(file_convert_service, "db_connection", scratch)
    try:
        with scratch() as db:
            ok, folder = file_api_service.create_folder(db, owner, "destination", file_type="folder")
            assert ok
            ok, files = file_api_service.upload_file(db, owner, None, [(b"Existing file", "existing.txt")])
            assert ok
            file = files[0]
        result = subprocess.run(
            [str(tsx_runner(root)), "--tsconfig", str(root / "tsconfig.app.json"), str(root / "scripts/verify-knowledge-files.ts")],
            cwd=root,
            timeout=90,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "DATASET_ACCEPTANCE_BASE": env["base"],
                "DATASET_ACCEPTANCE_TOKEN": env["jwt"],
                "DATASET_ACCEPTANCE_IDS": json.dumps([dataset, env["foreign"]]),
                "DATASET_ACCEPTANCE_FILE": file["id"],
                "DATASET_ACCEPTANCE_FOLDER": folder["id"],
            },
        )
        assert result.returncode == 0, (result.stdout + result.stderr).replace(env["jwt"], "[redacted]")
        assert "additive link and readback verified" in result.stdout
        with scratch() as db:
            linked = db.scalars(select(Document).join(File2Document, File2Document.document_id == Document.id).where(File2Document.file_id == file["id"])).one()
            assert linked.kb_id == dataset
            restored = db.get(File, file["id"])
            assert restored and restored.parent_id == file["parent_id"]
            assert env["storage_adapter"].get(restored.parent_id, restored.location) == b"Existing file"
    finally:
        with scratch() as db:
            db.execute(delete(File2Document).where(File2Document.file_id.in_(select(File.id).where(File.tenant_id == owner))))
            db.execute(delete(File).where(File.tenant_id == owner))
            db.commit()
