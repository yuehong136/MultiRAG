import logging
from typing import Literal

from sqlalchemy.orm import Session

from api.common.check_team_permission import check_file_team_permission
from api.db import FileType
from api.db.db_models import db_connection
from api.db.services.document_service import DocumentDeletePrecondition, DocumentService
from api.db.services.file2document_service import File2DocumentService
from api.db.services.file_service import FileService
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.skills.file_guard import is_python_core, is_skill_managed
from common.misc_utils import get_uuid


def convert_files(db: Session, file_ids: list[str], kb_ids: list[str], user_id: str, mode: Literal["replace", "add"] = "replace") -> None:
    """Keep selected documents, add missing pairs and optionally remove deselected pairs."""
    targets = list(dict.fromkeys(kb_ids))
    if not file_ids:
        return
    if any(not KnowledgebaseService.accessible(db, kb_id, user_id) for kb_id in targets):
        raise PermissionError("Dataset access changed during conversion.")
    retire: dict[str, DocumentDeletePrecondition] = {}
    for file_id in dict.fromkeys(file_ids):
        file = FileService.get_by_id(db, file_id)
        if not file:
            raise LookupError("File not found during conversion.")
        if file.type == FileType.FOLDER.value or not check_file_team_permission(db, file, user_id) or is_skill_managed(db, file_id) or is_python_core(db, file_id):
            raise PermissionError("Source file is unavailable for conversion.")
        expected_file = file.to_dict()
        existing_kb_ids: set[str] = set()
        informs = File2DocumentService.get_by_file_id(db, file_id)
        for inform in informs:
            doc_id = inform.document_id
            doc = DocumentService.get_by_id(db, doc_id)
            if not doc:
                logging.warning("Document not found for doc_id=%s, skipping remove_document", doc_id)
                continue
            existing_kb_ids.add(doc.kb_id)
            if mode == "replace" and doc.kb_id not in targets:
                if not KnowledgebaseService.accessible(db, doc.kb_id, user_id):
                    raise PermissionError("Source dataset access changed during conversion.")
                retire[doc_id] = DocumentDeletePrecondition(doc.kb_id, doc.source_type, doc.update_time, doc.update_date, doc.content_hash)

        for kb_id in targets:
            if kb_id in existing_kb_ids:
                continue
            File2DocumentService.create_document_for_file(
                db,
                file_id,
                kb_id,
                actor_id=user_id,
                expected_file=expected_file,
                document_id=get_uuid(),
            )

    # Attach first. Removing the last link of a KB-owned file can delete its
    # source object, and a failed replacement must leave the old links usable.
    for doc_id, expected in retire.items():
        doc = DocumentService.get_by_id(db, doc_id)
        if not doc:
            continue
        tenant_id = DocumentService.get_tenant_id(db, doc_id)
        if not tenant_id or not KnowledgebaseService.accessible(db, expected.kb_id, user_id):
            raise PermissionError("Source dataset is unavailable for replacement.")
        if not DocumentService.remove_document(db, doc, tenant_id, strict=True, precondition=expected):
            raise RuntimeError("Document removal failed during conversion.")


def convert_files_with_new_session(file_ids: list[str], kb_ids: list[str], user_id: str, mode: Literal["replace", "add"] = "replace") -> None:
    try:
        with db_connection() as db:
            convert_files(db, file_ids, kb_ids, user_id, mode)
    except Exception:
        logging.exception("convert_files failed")
