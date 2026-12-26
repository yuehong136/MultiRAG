import json
from contextlib import nullcontext
from unittest.mock import MagicMock

import pytest
from sqlalchemy import exc as sa_exc
from sqlalchemy.orm import Session

from api.apps import dataset_app
from api.db.db_models import Document
from api.db.services.doc_metadata_service import DocMetadataService
from api.db.services.document_service import (
    DeleteDocumentSnapshot,
    DocumentDeletePrecondition,
    DocumentService,
    OrphanFilePayload,
)
from api.db.services.file_service import FileService
from api.utils.api_utils import RetCode


class _FakeMappingResult:
    def __init__(self, one: dict | None = None, rows: list[dict] | None = None) -> None:
        self._one = one
        self._rows = rows or []

    def mappings(self) -> "_FakeMappingResult":
        return self

    def one_or_none(self) -> dict | None:
        return self._one

    def all(self) -> list[dict]:
        return list(self._rows)


class _FakeMutationResult:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount

    def all(self) -> list[str]:
        return ["task-1"]


class _PgConflictError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


def _build_conflict() -> sa_exc.OperationalError:
    return sa_exc.OperationalError("SELECT 1", {}, _PgConflictError("40P01"))


class _SessionDouble(Session):
    def __init__(self, side_effects: list[object]) -> None:
        super().__init__()
        self._side_effects = list(side_effects)
        self.executed_statements: list[object] = []
        self.rollback_mock = MagicMock()
        self._in_transaction = False

    def execute(self, statement, *args, **kwargs):
        self.executed_statements.append(statement)
        effect = self._side_effects.pop(0)
        if isinstance(effect, Exception):
            raise effect
        return effect

    def scalars(self, statement, *args, **kwargs):
        return self.execute(statement, *args, **kwargs)

    def begin(self):
        return nullcontext()

    def rollback(self) -> None:
        self.rollback_mock()

    def in_transaction(self) -> bool:
        return self._in_transaction

    @property
    def dirty(self) -> set[object]:
        return set()

    @property
    def new(self) -> set[object]:
        return set()

    @property
    def deleted(self) -> set[object]:
        return set()


def _build_session(*side_effects: object) -> _SessionDouble:
    db = _SessionDouble(list(side_effects))
    return db


def _successful_delete_side_effects(*, remaining_refs: int = 0, delete_file_rowcount: int = 1) -> list[object]:
    remaining_ref_rows = []
    if remaining_refs:
        remaining_ref_rows.append({"file_id": "file-1", "ref_count": remaining_refs})

    side_effects: list[object] = [
        _FakeMappingResult(
            one={
                "id": "doc-1",
                "kb_id": "kb-1",
                "parser_id": "naive",
                "token_num": 11,
                "chunk_num": 7,
                "thumbnail": "thumb.png",
                "location": "doc-1.pdf",
            }
        ),
        _FakeMappingResult(
            one={
                "id": "kb-1",
                "name": "Dataset A",
                "tenant_id": "tenant-1",
            }
        ),
        _FakeMappingResult(rows=[{"id": "link-1", "file_id": "file-1"}]),
        _FakeMappingResult(
            rows=[
                {
                    "id": "file-1",
                    "parent_id": "bucket-1",
                    "location": "doc-1.pdf",
                    "source_type": "knowledgebase",
                    "shared_object": bool(remaining_refs),
                }
            ]
        ),
        _FakeMappingResult(rows=remaining_ref_rows),
        _FakeMutationResult(1),  # delete tasks
        _FakeMutationResult(1),  # delete file2document
    ]
    if remaining_refs == 0:
        side_effects.append(_FakeMutationResult(delete_file_rowcount))
    side_effects.extend(
        [
            _FakeMutationResult(1),  # delete document
            _FakeMutationResult(1),  # update kb counters
            _FakeMappingResult(rows=[]),  # retire derived rows
        ]
    )
    return side_effects


def test_delete_document_db_state_returns_none_when_document_missing() -> None:
    db = _build_session(_FakeMappingResult(one=None))

    assert DocumentService._delete_document_db_state(db, "missing-doc") is None
    assert len(db.executed_statements) == 1


def test_delete_document_db_state_deletes_orphan_file_and_locks_rows() -> None:
    expected_sql = _successful_delete_side_effects()
    db = _build_session(*expected_sql)

    snapshot = DocumentService._delete_document_db_state(db, "doc-1")

    assert len(db.executed_statements) == len(expected_sql), "Ordinary deletes must not read or write table schemas"
    assert snapshot == DeleteDocumentSnapshot(
        doc_id="doc-1",
        kb_id="kb-1",
        kb_name="Dataset A",
        tenant_id="tenant-1",
        thumbnail="thumb.png",
        location="doc-1.pdf",
        candidate_file_ids=("file-1",),
        orphan_file_payloads=(
            OrphanFilePayload(
                file_id="file-1",
                bucket="kb-1",
                location="doc-1.pdf",
            ),
        ),
        task_ids=("task-1",),
    )

    executed_statements = db.executed_statements[:4]
    assert all(getattr(statement, "_for_update_arg", None) is not None for statement in executed_statements)


def test_delete_document_db_state_keeps_referenced_file_rows() -> None:
    db = _build_session(*_successful_delete_side_effects(remaining_refs=1))

    snapshot = DocumentService._delete_document_db_state(db, "doc-1")

    assert snapshot is not None
    assert snapshot.orphan_file_payloads == ()
    assert len(db.executed_statements) == 10
    assert db.executed_statements[-1].table.name == "t_ai_compilation_rows"


def test_delete_document_db_state_retries_transient_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("api.db.services.common_service.time.sleep", lambda _seconds: None)
    db = _build_session(_build_conflict(), *_successful_delete_side_effects())

    snapshot = DocumentService._delete_document_db_state(db, "doc-1")

    assert snapshot is not None
    db.rollback_mock.assert_called_once()


def test_remove_document_swallows_post_commit_cleanup_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = DeleteDocumentSnapshot(
        doc_id="doc-1",
        kb_id="kb-1",
        kb_name="Dataset A",
        tenant_id="tenant-1",
        thumbnail=None,
        location="doc-1.pdf",
        candidate_file_ids=("file-1",),
        orphan_file_payloads=(),
    )

    monkeypatch.setattr(DocumentService, "_delete_document_db_state", lambda _db, _doc_id: snapshot)
    monkeypatch.setattr(DocumentService, "_resolve_collection_name", lambda _tenant_id, _kb_name: "collection")
    monkeypatch.setattr(DocumentService, "delete_chunk_images", lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("chunk cleanup failed")))
    monkeypatch.setattr(
        "api.db.services.task_service.cancel_all_task_of",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("cancel failed")),
    )
    monkeypatch.setattr(
        DocMetadataService,
        "delete_document_metadata",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("metadata failed")),
    )

    class _ExplodingDocStore:
        def db_type(self) -> str:
            return "milvus"

        def has_collection(self, _collection_name: str) -> bool:
            raise RuntimeError("doc store unavailable")

        def search(self, *_args, **_kwargs):
            raise RuntimeError("graph search unavailable")

        def get_fields(self, *_args, **_kwargs):
            raise RuntimeError("graph fields unavailable")

    monkeypatch.setattr("api.db.services.document_service.settings.docStoreConn", _ExplodingDocStore())

    assert DocumentService.remove_document(_build_session(), Document(id="doc-1"), "tenant-x") is True
    assert DocumentService.remove_document(_build_session(), Document(id="doc-1"), "tenant-x", strict=True) is False


def test_dataset_delete_document_route_no_longer_runs_duplicate_db_deletes(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _build_session()
    user = type("User", (), {"id": "user-1"})()
    document = Document(id="doc-1", kb_id="kb-1")

    remove_document = MagicMock(return_value=True)
    file_delete = MagicMock()
    relation_delete = MagicMock()

    monkeypatch.setattr(dataset_app.KnowledgebaseService, "accessible", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(dataset_app.FileService, "get_root_folder", lambda *_args, **_kwargs: {"id": "root"})
    monkeypatch.setattr(dataset_app.FileService, "init_knowledgebase_docs", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(dataset_app.DocumentService, "get_by_id", lambda *_args, **_kwargs: document)
    monkeypatch.setattr(dataset_app.DocumentService, "get_tenant_id", lambda *_args, **_kwargs: "tenant-1")
    monkeypatch.setattr(dataset_app.DocumentService, "remove_document", remove_document)
    monkeypatch.setattr(dataset_app.File2DocumentService, "get_storage_address", lambda *_args, **_kwargs: ("kb-1", "doc-1.pdf"))
    monkeypatch.setattr(dataset_app.FileService, "filter_delete", file_delete)
    monkeypatch.setattr(dataset_app.File2DocumentService, "delete_by_document_id", relation_delete)

    result = dataset_app.delete_document("kb-1", "doc-1", db=db, user=user)
    payload = json.loads(result.body)

    assert payload["code"] == RetCode.SUCCESS
    remove_document.assert_called_once_with(db, document, "tenant-1")
    file_delete.assert_not_called()
    relation_delete.assert_not_called()


@pytest.mark.parametrize("index_state", [False, True, "unavailable"])
def test_remove_document_signals_deleted_tasks_and_only_skips_confirmed_missing_index(monkeypatch: pytest.MonkeyPatch, index_state: bool | str) -> None:
    from api.db.services import document_service as module
    from api.db.services import task_service

    snapshot = DeleteDocumentSnapshot(doc_id="doc-1", kb_id="kb-1", kb_name="Dataset", tenant_id="tenant-1", thumbnail=None, location=None, task_ids=("running-1", "running-2"))
    store = MagicMock()
    store.db_type.return_value = "milvus"
    if index_state == "unavailable":
        store.has_collection.side_effect = ConnectionError("offline")
    else:
        store.has_collection.return_value = index_state
    image_cleanup = MagicMock()
    signals = MagicMock()
    monkeypatch.setattr(DocumentService, "_delete_document_db_state", lambda *args: snapshot)
    monkeypatch.setattr(DocumentService, "_resolve_collection_name", lambda *args: "collection")
    monkeypatch.setattr(DocumentService, "delete_chunk_images", image_cleanup)
    monkeypatch.setattr(DocMetadataService, "delete_document_metadata", lambda *args: None)
    monkeypatch.setattr(module.settings, "docStoreConn", store)
    monkeypatch.setattr(task_service.REDIS_CONN, "set", signals)
    monkeypatch.setattr(task_service.TaskService, "query", lambda *args, **kwargs: pytest.fail("deleted task IDs must not be queried again"))
    assert DocumentService.remove_document(_build_session(), Document(id="doc-1"), "tenant-1") is True
    assert [call.args for call in signals.call_args_list] == [("running-1-cancel", "x"), ("running-2-cancel", "x")]
    assert image_cleanup.called is (index_state is not False)
    assert store.search.called is (index_state is not False)
    assert store.delete.called is (index_state is not False)


def test_conditional_delete_checks_revision_inside_owned_transaction() -> None:
    db = _build_session(_FakeMappingResult(one=None))
    db._in_transaction = True
    precondition = DocumentDeletePrecondition("kb-1", "s3", 7, None, "hash")
    assert DocumentService.remove_document(db, Document(id="doc-1"), "tenant-1", precondition=precondition) is False
    db.rollback_mock.assert_called_once()
    assert len(db.executed_statements) == 1
    statement = db.executed_statements[0]
    from sqlalchemy.dialects import postgresql

    compiled = statement.compile(dialect=postgresql.dialect())
    assert str(compiled).endswith("FOR UPDATE")
    assert f"{Document.__tablename__}.update_date IS NULL" in str(compiled)
    assert set(compiled.params.values()) == {"doc-1", "kb-1", "s3", 7, "hash"}


def test_conditional_delete_skips_table_and_folder_writes_when_revision_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    precondition = DocumentDeletePrecondition("kb-1", "s3", 7, None, "hash")
    document = Document(id="doc-1", kb_id="kb-1", parser_id="table")
    monkeypatch.setattr(DocumentService, "get_by_id", lambda *_: document)
    monkeypatch.setattr(DocumentService, "get_tenant_id", lambda *_: "tenant-1")
    remove = MagicMock(return_value=False)
    monkeypatch.setattr(DocumentService, "remove_document", remove)
    forbidden = MagicMock(side_effect=AssertionError("conditional rejection wrote unrelated state"))
    monkeypatch.setattr(FileService, "get_root_folder", forbidden)
    monkeypatch.setattr(FileService, "init_knowledgebase_docs", forbidden)
    monkeypatch.setattr(DocumentService, "count_by_kb_id", forbidden)
    from api.db.services.knowledgebase_service import KnowledgebaseService

    monkeypatch.setattr(KnowledgebaseService, "delete_field_map", forbidden)
    db = _build_session()
    assert FileService.delete_docs(db, ["doc-1"], "tenant-1", delete_preconditions={"doc-1": precondition}) == ""
    remove.assert_called_once_with(db, document, "tenant-1", precondition=precondition)
    forbidden.assert_not_called()


def test_conditional_delete_never_falls_back_to_unconditional_missing_precondition() -> None:
    with pytest.raises(ValueError, match="every document"):
        FileService.delete_docs(_build_session(), ["doc-1"], "tenant-1", delete_preconditions={})


def test_conditional_delete_ignores_document_removed_by_another_deleter(monkeypatch: pytest.MonkeyPatch) -> None:
    precondition = DocumentDeletePrecondition("kb-1", "s3", 7, None, "hash")
    monkeypatch.setattr(DocumentService, "get_by_id", lambda *_: None)
    forbidden = MagicMock(side_effect=AssertionError("missing conditional target caused writes"))
    monkeypatch.setattr(FileService, "get_root_folder", forbidden)
    monkeypatch.setattr(DocumentService, "get_tenant_id", forbidden)
    monkeypatch.setattr(DocumentService, "remove_document", forbidden)
    assert FileService.delete_docs(_build_session(), ["doc-1"], "tenant-1", delete_preconditions={"doc-1": precondition}) == ""
    forbidden.assert_not_called()
