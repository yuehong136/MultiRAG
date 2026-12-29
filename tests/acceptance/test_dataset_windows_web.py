"""Real Web list windows over tenant-scoped SQL and document-scoped Milvus."""

import json
import os
import subprocess
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa

from api.db.db_models import Knowledgebase
from tests.support.rest_chunk_retrieval_contract import RestChunkContract
from tests.support.rest_chunk_retrieval_contract import rest_chunk_contract as rest_chunk_contract
from tests.support.rest_chunk_retrieval_contract import runtime_upload_api as runtime_upload_api
from tests.support.rest_chunk_retrieval_contract import search_api as search_api
from tests.support.web_consumer import tsx_runner


def test_dataset_and_chunk_windows(rest_chunk_contract: RestChunkContract) -> None:
    ctx = rest_chunk_contract
    env = ctx.env
    root = Path(os.environ["WEB_DATASET_CHECKOUT"])
    owner, outsider = env["owners"]
    script = Path(__file__).resolve().parents[1] / "support/dataset_windows_web_consumer.mts"
    assert tsx_runner(root).is_file() and script.is_file()
    for i in range(5):
        ctx.add(f"contract marker{i} 资料")
    ctx.wait_for_count(5)
    chunks = ctx.snapshot()
    rows = []
    for i in range(207):
        user = outsider if i == 205 else owner
        rows.append(
            {
                "id": uuid4().hex,
                "tenant_id": user,
                "created_by": user,
                "name": f"window-fixture {i:03d}",
                "update_time": 1700000000000 + i,
                "permission": "me",
                "embd_id": "controlled",
                "parser_id": "manual" if i < 101 else "naive",
                "status": "0" if i == 206 else "1",
            }
        )
    ids = [row["id"] for row in rows]
    scope = Knowledgebase.id.in_(ids)
    journal = env["journal"]
    journal.event("reserve-window-datasets", database=env["engine"].url.database, ids=ids)

    def snapshot() -> list[sa.Row]:
        with env["engine"].connect() as db:
            return list(db.execute(sa.select(Knowledgebase.__table__).where(scope).order_by(Knowledgebase.id)))

    assert not snapshot()
    try:
        with env["engine"].begin() as db:
            db.execute(sa.insert(Knowledgebase), list(reversed(rows)))
        before = snapshot()
        assert len(before) == len(rows)
        result = subprocess.run(
            [str(tsx_runner(root)), "--tsconfig", str(root / "tsconfig.app.json"), str(script)],
            cwd=root,
            timeout=90,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "DATASET_WINDOW_BASE": env["base"],
                "DATASET_WINDOW_TOKEN": env["jwt"],
                "DATASET_WINDOW_OWNER": owner,
                "DATASET_WINDOW_SELECTION": json.dumps(ids),
                "DATASET_WINDOW_ID": env["dataset"],
                "DATASET_WINDOW_DOC": env["doc"],
            },
        )
        assert result.returncode == 0, result.stdout + result.stderr
        evidence = json.loads(result.stdout)
        assert evidence["totals"] == [0, 100, 101, 205, 205]
        assert evidence["selection_sizes"] == [100, 100, 5]
        assert evidence["denied_selections"] == 2
        assert evidence["chunk_pages"] == [2, 2, 1]
        journal.event("dataset-window-readback", **evidence)
        assert snapshot() == before
        assert chunks == ctx.snapshot()
    finally:
        with env["engine"].begin() as db:
            db.execute(sa.delete(Knowledgebase).where(scope))
        assert not snapshot()
        journal.event("dataset-window-cleanup", remaining=0)
