import logging
from dataclasses import replace
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from api.common.check_team_permission import check_file_team_permission
from api.db import FileType
from api.db.db_models import File, db_connection
from api.db.services.document_service import DocumentDeletePrecondition, DocumentService, FileUnlink
from api.db.services.file2document_service import File2DocumentService
from api.db.services.file_service import FileService
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.skills.file_guard import is_python_core, is_skill_managed
from common import settings
from common.constants import FileSource
from common.misc_utils import get_uuid


def _retire(db: Session, doc_id: str, expected: DocumentDeletePrecondition) -> None:
    unlink = expected.unlink
    if unlink is None:
        raise ValueError("Missing file link precondition.")
    db.expire_all()
    doc = DocumentService.get_by_id(db, doc_id)
    tenant_id = DocumentService.get_tenant_id(db, doc_id)
    if not doc or not tenant_id or not KnowledgebaseService.accessible(db, expected.kb_id, unlink.actor_id):
        raise PermissionError("Source dataset is unavailable for replacement.")
    source = unlink.source
    file_id, parent = source["id"], source["parent_id"]
    local_key: str | None = None
    try:
        if source["source_type"] == FileSource.KNOWLEDGEBASE and source["type"] != FileType.VIRTUAL.value and len(File2DocumentService.get_by_file_id(db, file_id)) == 1:
            # Preserve the last readable source before the delete transaction.
            # Its locked mapping, folder and version must still match at commit.
            folder = db.get(File, parent)
            if not folder or folder.tenant_id != source["tenant_id"] or folder.type != FileType.FOLDER.value or parent in {".", ".."} or any(c in parent for c in "/\\\x00"):
                raise PermissionError("Source folder is unavailable.")
            content = File2DocumentService._read_dataset_source(db, file_id, unlink.actor_id)
            key = get_uuid()
            if len(content) != source["size"] or settings.STORAGE_IMPL.get_bytes(parent, key) is not None:
                raise RuntimeError("Source content cannot be preserved.")
            local_key = key
            if settings.STORAGE_IMPL.put(parent, key, content) is False or settings.STORAGE_IMPL.get_bytes(parent, key) != content:
                raise RuntimeError("Failed to verify detached source.")
            expected = replace(expected, unlink=replace(unlink, local_key=key))
        if not DocumentService.remove_document(db, doc, tenant_id, strict=True, precondition=expected):
            raise RuntimeError("Document removal failed during conversion.")
    except Exception:
        db.rollback()
        # Strict cleanup can fail *after* commit. Never remove a published copy.
        if local_key and db.scalar(select(File.id).where(File.parent_id == parent, File.location == local_key).limit(1)) is None:
            if settings.STORAGE_IMPL.rm(parent, local_key) is False or settings.STORAGE_IMPL.get_bytes(parent, local_key) is not None:
                raise RuntimeError("Failed to clean up detached source.")
        raise


def convert_files(db: Session, file_ids: list[str], kb_ids: list[str], user_id: str, mode: Literal["replace", "add"], remove_kb_ids: list[str] | None = None) -> None:
    """Authorize the entire selection before adding missing pairs and retiring explicit sources."""
    targets = list(dict.fromkeys(kb_ids))
    removals = set(remove_kb_ids) if remove_kb_ids is not None else None
    if not file_ids or mode not in ("add", "replace") or (removals and (mode == "add" or removals.intersection(targets))):
        raise ValueError("Invalid conversion request.")
    if any(not KnowledgebaseService.accessible(db, kb_id, user_id) for kb_id in set(targets).union(removals or ())):
        raise PermissionError("Dataset access changed during conversion.")

    retire: dict[str, DocumentDeletePrecondition] = {}
    additions: list[tuple[str, str, dict[str, Any]]] = []
    for file_id in dict.fromkeys(file_ids):
        file = FileService.get_by_id(db, file_id)
        if not file:
            raise LookupError("File not found during conversion.")
        if file.type == FileType.FOLDER.value or not check_file_team_permission(db, file, user_id) or is_skill_managed(db, file_id) or is_python_core(db, file_id):
            raise PermissionError("Source file is unavailable for conversion.")
        expected_file = file.to_dict()
        existing_kb_ids: set[str] = set()
        for link in File2DocumentService.get_by_file_id(db, file_id):
            doc = DocumentService.get_by_id(db, link.document_id)
            if not doc:
                raise LookupError("Invalid source file mapping.")
            existing_kb_ids.add(doc.kb_id)
            if mode == "replace" and (doc.kb_id in removals if removals is not None else doc.kb_id not in targets):
                if not KnowledgebaseService.accessible(db, doc.kb_id, user_id) or len(File2DocumentService.get_by_document_id(db, doc.id)) != 1:
                    raise PermissionError("Source dataset access changed during conversion.")
                unlink = FileUnlink(user_id, link.id, expected_file, doc.location)
                retire[doc.id] = DocumentDeletePrecondition(doc.kb_id, doc.source_type, doc.update_time, doc.update_date, doc.content_hash, unlink)

        additions.extend((file_id, kb_id, expected_file) for kb_id in targets if kb_id not in existing_kb_ids)

    # Attach first, preserving old links if copying a new target fails.
    for file_id, kb_id, expected_file in additions:
        File2DocumentService.create_document_for_file(db, file_id, kb_id, actor_id=user_id, expected_file=expected_file, document_id=get_uuid())
    for doc_id, expected in retire.items():
        _retire(db, doc_id, expected)


def convert_files_with_new_session(file_ids: list[str], kb_ids: list[str], user_id: str, mode: Literal["replace", "add"], remove_kb_ids: list[str] | None = None) -> None:
    try:
        with db_connection() as db:
            convert_files(db, file_ids, kb_ids, user_id, mode, remove_kb_ids)
    except Exception:
        if mode == "replace":
            raise
        logging.exception("Background file addition failed")
