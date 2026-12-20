import asyncio
import base64
import json
import logging
import re
import socket
import time
from collections.abc import Awaitable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urljoin
from uuid import uuid4

import requests
import xxhash
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.db import KNOWLEDGEBASE_FOLDER_NAME, FileType
from api.db.db_models import Document, File, File2Document, Knowledgebase, PythonSkillCoreSpace
from api.db.services import duplicate_name
from api.db.services.common_service import CommonService
from api.db.services.document_service import DocumentDeletePrecondition, DocumentService
from api.db.services.file2document_service import File2DocumentService
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.skills.file_guard import SKILL_SOURCES, file_folder_lock, ordinary_folders
from api.utils.file_utils import filename_type, read_potential_broken_pdf, sanitize_path, thumbnail_img
from api.utils.validation_utils import validate_upload_parser_config
from common import settings
from common.constants import MAXIMUM_PAGE_NUMBER, FileSource, ParserType, TaskStatus
from common.misc_utils import get_uuid
from common.safe_crawl import SafeCrawlNetwork
from common.ssrf_guard import assert_url_is_safe, pin_dns
from common.variable_utils import get_variable_param_value
from core.llm.cv_model.models.gptv4 import GptV4


class UploadInfoArgumentError(ValueError):
    """Invalid runtime upload input or rejected URL fetch."""


class UploadInfoCleanupError(RuntimeError):
    """Upload failed and compensation could not be confirmed."""


class RuntimeAttachmentError(ValueError):
    """An owner-scoped runtime attachment cannot be restored or parsed."""


class RuntimeUploadCleanupError(RuntimeError):
    """Runtime upload deletion could not be confirmed and must be retried."""


class FileService(CommonService):
    model = File
    _ALLOWED_CRAWL_SCHEMES = frozenset({"http", "https"})
    _MAX_CRAWL_REDIRECTS = 10
    _REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})

    def __init__(self):
        super().__init__(File)

    @classmethod
    def get_by_pf_id(cls, db: Session, tenant_id: str, pf_id: str, page_number: int, items_per_page: int, orderby: str, desc: bool, keywords: str | None = None) -> tuple[list[dict], int]:
        query = db.query(cls.model).filter(
            cls.model.tenant_id == tenant_id, cls.model.parent_id == pf_id, cls.model.id != pf_id, or_(cls.model.source_type.is_(None), cls.model.source_type.not_in(SKILL_SOURCES))
        )

        query = query.filter(cls.model.id.not_in(select(PythonSkillCoreSpace.folder_id).where(PythonSkillCoreSpace.state != "active")))

        if keywords:
            query = query.filter(func.lower(cls.model.name).contains(keywords.lower()))

        count = query.count()

        if desc:
            query = query.order_by(getattr(cls.model, orderby).desc(), cls.model.id.desc())
        else:
            query = query.order_by(getattr(cls.model, orderby).asc(), cls.model.id.asc())

        files = query.offset((page_number - 1) * items_per_page).limit(items_per_page).all()

        res_files = [file.to_dict() for file in files]
        for file in res_files:
            if file["type"] == FileType.FOLDER.value:
                file["size"] = cls.get_folder_size(db, file["id"], tenant_id)
                file["kbs_info"] = []
                # 检查该文件夹是否有子文件夹
                children = (
                    db.query(cls.model)
                    .filter(
                        cls.model.tenant_id == tenant_id,
                        cls.model.parent_id == file["id"],
                        cls.model.id != file["id"],
                        or_(cls.model.source_type.is_(None), cls.model.source_type.not_in(SKILL_SOURCES)),
                    )
                    .all()
                )

                file["has_child_folder"] = any(child.to_dict()["type"] == FileType.FOLDER.value for child in children)
            else:
                file["kbs_info"] = cls.get_kb_id_by_file_id(db, file["id"])

        return res_files, count

    @classmethod
    def get_kb_id_by_file_id(cls, db: Session, file_id: str) -> list[dict]:
        """
        根据文件ID获取关联的知识库信息

        Args:
            db: 数据库会话
            file_id: 文件ID

        Returns:
            知识库信息列表，包含 kb_id, kb_name, document_id
        """
        stmt = (
            select(Knowledgebase.id, Knowledgebase.name, File2Document.document_id)
            .select_from(cls.model)
            .join(File2Document, File2Document.file_id == cls.model.id)
            .join(Document, File2Document.document_id == Document.id)
            .join(Knowledgebase, Knowledgebase.id == Document.kb_id)
            .where(cls.model.id == file_id)
        )
        result = db.execute(stmt).all()
        if not result:
            return []
        return [{"kb_id": row.id, "kb_name": row.name, "document_id": row.document_id} for row in result]

    @classmethod
    def get_by_pf_id_name(cls, db: Session, id: str, name: str, tenant_id: str) -> File | None:
        return db.scalar(select(cls.model).filter_by(parent_id=id, name=name, tenant_id=tenant_id).limit(1))

    @classmethod
    def get_id_list_by_id(cls, db: Session, id: str, name: list[str], count: int, res: list[str], tenant_id: str) -> list[str]:
        if count < len(name):
            file = cls.get_by_pf_id_name(db, id, name[count], tenant_id)
            if file:
                res.append(file.id)
                return cls.get_id_list_by_id(db, file.id, name, count + 1, res, tenant_id)
            else:
                return res
        else:
            return res

    @classmethod
    def get_all_innermost_file_ids(cls, db: Session, folder_id: str, result_ids: list[str]) -> list[str]:
        """Expand only ordinary file leaves, even for self-parented roots and cyclic trees."""
        root = db.get(cls.model, folder_id)
        if not root or root.type != FileType.FOLDER.value:
            return result_ids
        pending = [folder_id]
        seen = set(result_ids)
        while pending:
            parent = pending.pop()
            if parent in seen:
                continue
            seen.add(parent)
            children = select(cls.model).where(cls.model.parent_id == parent, cls.model.id != parent).order_by(cls.model.id)
            for child in db.scalars(children):
                if child.id in seen or child.source_type in (*SKILL_SOURCES, "python_skill_space_core"):
                    continue
                if child.type == FileType.FOLDER.value:
                    if child.tenant_id != root.tenant_id:
                        raise PermissionError("Folder ownership mismatch.")
                    pending.append(child.id)
                else:
                    seen.add(child.id)
                    result_ids.append(child.id)
        return result_ids

    @classmethod
    def get_all_file_ids_by_tenant_id(cls, db: Session, tenant_id: str) -> list[dict]:
        """根据tenant_id批量查询所有文件ID，使用分页避免内存溢出"""
        stmt = select(cls.model.id).where(cls.model.tenant_id == tenant_id).order_by(cls.model.create_time.asc())

        offset, limit = 0, 100
        res = []

        while True:
            try:
                file_batch = db.execute(stmt.offset(offset).limit(limit)).scalars().all()

                if not file_batch:
                    break

                res.extend([{"id": file_id} for file_id in file_batch])
                offset += limit
            except Exception:
                logging.exception("Failed to get file IDs for tenant_id=%s at offset %d", tenant_id, offset)
                break

        return res

    @classmethod
    def create_folder(cls, db: Session, file: File, parent_id: str, name: list[str], count: int) -> File:
        if count > len(name) - 2:
            return file
        else:
            new_file = cls.insert(
                db,
                {"id": get_uuid(), "parent_id": parent_id, "tenant_id": file.tenant_id, "created_by": file.created_by, "name": name[count], "location": "", "size": 0, "type": FileType.FOLDER.value},
            )
            return cls.create_folder(db, new_file, new_file.id, name, count + 1)

    @classmethod
    def is_parent_folder_exist(cls, db: Session, parent_id: str, tenant_id: str) -> bool:
        return db.scalar(select(cls.model.id).filter_by(id=parent_id, tenant_id=tenant_id, type=FileType.FOLDER.value)) is not None

    @classmethod
    def _ensure_folder(cls, db: Session, tenant_id: str, parent_id: str | None, name: str, source_type: str) -> tuple[dict[str, Any], bool]:
        """Serialize first creation across workers and both backends, including the first root."""
        if not tenant_id:
            raise ValueError("Tenant ID is required")
        if parent_id is not None and not cls.is_parent_folder_exist(db, parent_id, tenant_id):
            raise PermissionError("Folder not found")
        stmt = ordinary_folders(tenant_id)
        if parent_id is None:
            stmt = stmt.where(File.parent_id == File.id)
        else:
            stmt = stmt.where(File.parent_id == parent_id, File.name == name, File.id != parent_id)
        candidates = db.scalars(stmt.limit(2)).all()
        if len(candidates) == 1 or (parent_id is None and candidates):
            return candidates[0].to_dict(), False

        # A row lock alone cannot protect a missing root. The key is shared with Go FileDAO.
        db.execute(file_folder_lock(tenant_id))
        folders = db.scalars(stmt.with_for_update().execution_options(populate_existing=True)).all()
        if folders:
            keep = folders[0]
            if parent_id is not None:
                for duplicate in folders[1:]:
                    # Local blobs use the parent ID as their bucket. Keep that ID for
                    # such children and never rewrite another tenant's ancestry.
                    children = select(File.id).where(
                        File.parent_id == duplicate.id,
                        or_(File.tenant_id != tenant_id, (File.type != FileType.FOLDER.value) & File.source_type.is_distinct_from(FileSource.KNOWLEDGEBASE) & (File.location != "")),
                    )
                    if db.scalar(children.limit(1)) or db.scalar(select(File2Document.id).where(File2Document.file_id == duplicate.id).limit(1)):
                        duplicate.name = f"Recovered folder {duplicate.id}"
                        continue
                    db.execute(update(File).where(File.tenant_id == tenant_id, File.parent_id == duplicate.id).values(parent_id=keep.id))
                    db.delete(duplicate)
            result = keep.to_dict()
            db.commit()
            return result, False
        identity = get_uuid()
        file = cls.insert(
            db,
            {
                "id": identity,
                "parent_id": parent_id or identity,
                "tenant_id": tenant_id,
                "created_by": tenant_id,
                "name": name,
                "type": FileType.FOLDER.value,
                "size": 0,
                "location": "",
                "source_type": source_type,
            },
        )
        return file.to_dict(), True

    @classmethod
    def get_root_folder(cls, db: Session, tenant_id: str) -> dict[str, Any]:
        return cls._ensure_folder(db, tenant_id, None, "/", FileSource.LOCAL)[0]

    @classmethod
    def init_skills_folder(cls, db: Session, root_id: str, tenant_id: str) -> None:
        cls._ensure_folder(db, tenant_id, root_id, "skills", "system")

    @classmethod
    def get_kb_folder(cls, db: Session, tenant_id: str) -> dict[str, Any]:
        root_id = cls.get_root_folder(db, tenant_id)["id"]
        return cls.new_a_file_from_kb(db, tenant_id, KNOWLEDGEBASE_FOLDER_NAME, root_id)

    @classmethod
    def new_a_file_from_kb(cls, db: Session, tenant_id: str, name: str, parent_id: str) -> dict[str, Any]:
        return cls._ensure_folder(db, tenant_id, parent_id, name, FileSource.KNOWLEDGEBASE)[0]

    @classmethod
    def init_knowledgebase_docs(cls, db: Session, root_id: str, tenant_id: str) -> None:
        folder, created = cls._ensure_folder(db, tenant_id, root_id, KNOWLEDGEBASE_FOLDER_NAME, FileSource.KNOWLEDGEBASE)
        if not created:
            return
        for kb in db.query(Knowledgebase).filter_by(tenant_id=tenant_id).all():
            kb_folder = cls.new_a_file_from_kb(db, tenant_id, kb.name, folder["id"])
            for doc in DocumentService.query(db, kb_id=kb.id):
                cls.add_file_from_kb(db, doc.to_dict(), kb_folder["id"], tenant_id)

    @classmethod
    def get_parent_folder(cls, db: Session, file_id: str) -> File:
        file = db.query(cls.model).filter_by(id=file_id).first()
        if file:
            parent_file = cls.get_by_id(db, file.parent_id)
            if parent_file:
                return parent_file
            raise RuntimeError("Database error (File retrieval)!")
        raise RuntimeError("Database error (File doesn't exist)!")

    @classmethod
    def get_all_parent_folders(cls, db: Session, start_id: str) -> list[File]:
        parent_folders = []
        seen: set[str] = set()
        current_id = start_id
        while current_id:
            if current_id in seen:
                raise ValueError("File ancestry contains a cycle")
            seen.add(current_id)
            file = cls.get_by_id(db, current_id)
            if file and file.parent_id != file.id:
                parent_folders.append(file)
                current_id = file.parent_id
            else:
                if file:
                    parent_folders.append(file)
                break
        return parent_folders

    @classmethod
    def insert(cls, db: Session, file_data: dict) -> File:
        if not cls.save(db, **file_data):
            raise RuntimeError("Database error (File)!")
        return File(**file_data)

    @classmethod
    def delete(cls, db: Session, file: File) -> int:
        return cls.delete_by_id(db, file.id)

    @classmethod
    def delete_by_pf_id(cls, db: Session, folder_id: str) -> int:
        return db.query(cls.model).filter_by(parent_id=folder_id).delete(synchronize_session=False)

    @classmethod
    def delete_folder_by_pf_id(cls, db: Session, user_id: str, folder_id: str) -> int:
        try:
            files = db.query(cls.model).filter_by(tenant_id=user_id, parent_id=folder_id).all()
            for file in files:
                cls.delete_folder_by_pf_id(db, user_id, file.id)
            return db.query(cls.model).filter_by(tenant_id=user_id, id=folder_id).delete(synchronize_session=False)
        except Exception:
            logging.exception("delete_folder_by_pf_id")
            raise RuntimeError("Database error (File retrieval)!")

    @classmethod
    def get_file_count(cls, db: Session, tenant_id: str) -> int:
        return db.query(cls.model).filter_by(tenant_id=tenant_id).count()

    @classmethod
    def get_folder_size(cls, db: Session, folder_id: str, tenant_id: str | None = None) -> int:
        if tenant_id is None:
            # Legacy roots used the tenant ID directly without a parent row.
            tenant_id = db.scalar(select(File.tenant_id).where(File.id == folder_id)) or folder_id
        size = 0

        def dfs(parent_id: str) -> None:
            nonlocal size
            for f in (
                db.query(cls.model)
                .filter_by(parent_id=parent_id, tenant_id=tenant_id)
                .filter(cls.model.id != parent_id, or_(cls.model.source_type.is_(None), cls.model.source_type.not_in(SKILL_SOURCES)))
                .all()
            ):
                size += f.size
                if f.type == FileType.FOLDER.value:
                    dfs(f.id)

        dfs(folder_id)
        return size

    @classmethod
    def add_file_from_kb(cls, db: Session, doc: dict[str, Any], kb_folder_id: str, tenant_id: str, *, actor_id: str | None = None, create_document: bool = False) -> None:
        # The omitted actor is reserved for existing owner maintenance calls.
        File2DocumentService.create_file_for_document(db, doc["id"], kb_folder_id, actor_id=tenant_id if actor_id is None else actor_id, new_document=doc if create_document else None)

    @classmethod
    def move_file(cls, db: Session, file_ids: list[str], folder_id: str):
        try:
            cls.filter_update(db, [cls.model.id.in_(file_ids)], {"parent_id": folder_id})
        except Exception:
            logging.exception("move_file")
            raise RuntimeError("Database error (File move)!")

    @classmethod
    def upload_document(
        cls,
        db: Session,
        kb: Knowledgebase,
        file_objs: list,
        user_id: str,
        labels: list[str] | None = None,
        src: str = "local",
        parent_path: str | None = None,
        parser_config_override: dict[str, Any] | None = None,
    ) -> tuple[list[str], list[tuple[dict, bytes]]]:
        overrides = validate_upload_parser_config(parser_config_override) if parser_config_override is not None else {}
        parser_config = {**(kb.parser_config or {}), **overrides}
        if overrides:
            parser_config["table_column_overrides"] = dict(overrides)
        # 初始化根文件夹和知识库文件夹
        if user_id == kb.tenant_id:
            root_folder = cls.get_root_folder(db, kb.tenant_id)
            cls.init_knowledgebase_docs(db, root_folder["id"], kb.tenant_id)
        kb_root_folder = cls.get_kb_folder(db, kb.tenant_id)
        kb_folder = cls.new_a_file_from_kb(db, kb.tenant_id, kb.name, kb_root_folder["id"])

        safe_parent_path = sanitize_path(parent_path)

        err, files_info = [], []
        for file_obj in file_objs:
            # 支持 FileObj 对象（带 id/read()）和原始 (blob, filename) 元组两种格式
            if isinstance(file_obj, tuple):
                file_blob, filename = file_obj
                file_id = None
            else:
                file_blob = file_obj.read()
                filename = file_obj.filename
                file_id = file_obj.id if hasattr(file_obj, "id") else None

            # 如果文档 id 已存在，直接更新存储内容而非新建
            if file_id is not None:
                existing_doc = DocumentService.get_by_id(db, file_id)
                if existing_doc is not None:
                    try:
                        if str(existing_doc.kb_id) != str(kb.id):
                            logging.warning(
                                "Existing document id collision detected for %s: belongs to kb_id=%s, incoming kb_id=%s. Skipping update to avoid cross-KB overwrite.",
                                file_id,
                                existing_doc.kb_id,
                                kb.id,
                            )
                            user_msg = "Existing document id collision with another knowledge base; skipping update."
                            err.append(filename + ": " + user_msg)
                            continue
                        new_hash = getattr(file_obj, "fingerprint", None) or xxhash.xxh128(file_blob).hexdigest()
                        old_hash = existing_doc.content_hash or ""
                        settings.STORAGE_IMPL.put(kb.id, existing_doc.location, file_blob)
                        existing_doc.size = len(file_blob)
                        existing_doc.content_hash = new_hash
                        doc_dict = existing_doc.to_dict()
                        DocumentService.update_by_id(db, file_id, doc_dict)
                        if new_hash != old_hash:
                            files_info.append((doc_dict, file_blob))
                    except Exception as exc:
                        logging.exception(f"Failed to update document {file_id}: {exc}")
                        err.append(filename + ": " + str(exc))
                    continue

            doc: dict[str, Any] | None = None
            allocated: list[str] = []
            bucket = kb.id
            try:
                DocumentService.check_doc_health(db, kb.tenant_id, filename)
                if not db.scalar(select(Knowledgebase.id).where(Knowledgebase.id == bucket).with_for_update()):
                    raise LookupError("Dataset is unavailable.")
                filename = duplicate_name(lambda *args, **kwargs: DocumentService.query(db, *args, **kwargs), name=filename, kb_id=kb.id)

                filetype = filename_type(filename)
                if filetype == FileType.OTHER.value:
                    raise RuntimeError("This type of file has not been supported yet!")

                location = filename if not safe_parent_path else f"{safe_parent_path}/{filename}"
                while settings.STORAGE_IMPL.obj_exist(kb.id, location):
                    location += "_"

                # 如果是PDF文件，尝试修复可能损坏的PDF
                if filetype == FileType.PDF.value:
                    file_blob = read_potential_broken_pdf(file_blob)

                allocated.append(location)
                receipt = settings.STORAGE_IMPL.put(bucket, location, file_blob)
                if receipt is False or (receipt is None and not settings.STORAGE_IMPL.obj_exist(bucket, location)):
                    raise RuntimeError("Failed to store uploaded file.")

                if file_id is None:
                    file_id = get_uuid()

                img = thumbnail_img(filename, file_blob)
                thumbnail_location = ""
                if img is not None:
                    thumbnail_location = f"thumbnail_{file_id}.png"
                    if settings.STORAGE_IMPL.obj_exist(bucket, thumbnail_location):
                        raise RuntimeError("Thumbnail location is already in use.")
                    allocated.append(thumbnail_location)
                    receipt = settings.STORAGE_IMPL.put(bucket, thumbnail_location, img)
                    if receipt is False or (receipt is None and not settings.STORAGE_IMPL.obj_exist(bucket, thumbnail_location)):
                        raise RuntimeError("Failed to store thumbnail.")

                doc = {
                    "id": file_id,
                    "kb_id": kb.id,
                    "parser_id": cls.get_parser(filetype, filename, kb.parser_id),
                    "pipeline_id": kb.pipeline_id,
                    "parser_config": dict(parser_config),
                    "created_by": user_id,
                    "type": filetype,
                    "name": filename,
                    "source_type": src,
                    "suffix": Path(filename).suffix.lstrip("."),
                    "location": location,
                    "size": len(file_blob),
                    "thumbnail": thumbnail_location,
                    "content_hash": getattr(file_obj, "fingerprint", None) or xxhash.xxh128(file_blob).hexdigest(),
                    "auth": json.dumps(labels) if labels else None,  # 将 labels 转换为 JSON 字符串
                }
                cls.add_file_from_kb(db, doc, kb_folder["id"], kb.tenant_id, actor_id=user_id, create_document=True)
                files_info.append((doc, file_blob))
            except Exception as exc:
                db.rollback()
                if not allocated:
                    err.append(f"{filename}: {exc!s}")
                    continue
                # A lost commit response must not delete bytes referenced by a committed upload.
                try:
                    with db.begin():
                        # A concurrent upload may have reused a key after rollback.
                        if not db.scalar(select(Knowledgebase.id).where(Knowledgebase.id == bucket).with_for_update()):
                            raise UploadInfoCleanupError("Dataset is unavailable.")
                        committed = db.scalar(select(Document.id).where(Document.kb_id == bucket, Document.location == location))
                        if doc is not None and committed == file_id and db.scalar(select(File2Document.id).where(File2Document.document_id == file_id)):
                            files_info.append((doc, file_blob))
                            continue
                        failed = False
                        for key in reversed(allocated):
                            if db.scalar(select(Document.id).where(Document.kb_id == bucket, or_(Document.location == key, Document.thumbnail == key))):
                                continue
                            try:
                                receipt = settings.STORAGE_IMPL.rm(bucket, key)
                                if receipt is False or settings.STORAGE_IMPL.obj_exist(bucket, key) is not False:
                                    failed = True
                            except Exception:
                                failed = True
                                logging.exception("Dataset object cleanup failed")
                        if failed:
                            raise UploadInfoCleanupError("Object cleanup could not be confirmed.")
                except Exception:
                    db.rollback()
                    logging.exception("Dataset upload cleanup failed")
                    err.append(f"{filename}: Upload failed and cleanup could not be confirmed.")
                else:
                    err.append(f"{filename}: Document creation failed.")

        return err, files_info

    @classmethod
    def list_all_files_by_parent_id(cls, db: Session, parent_id: str) -> list[File]:
        """
        根据父文件夹ID查询所有子文件和子文件夹

        Args:
            db: 数据库会话
            parent_id: 父文件夹ID

        Returns:
            文件列表
        """
        try:
            stmt = select(cls.model).where(cls.model.parent_id == parent_id, cls.model.id != parent_id)
            files = db.execute(stmt).scalars().all()
            return list(files)
        except Exception:
            logging.exception("list_by_parent_id failed")
            raise RuntimeError("Database error (list_by_parent_id)!")

    @staticmethod
    def parse_docs(file_data: Sequence[tuple[bytes, str]], user_id: str) -> str:
        with ThreadPoolExecutor(max_workers=12) as exe:
            threads = [exe.submit(FileService.parse, filename, blob, False, user_id) for blob, filename in file_data]
            res = [th.result() for th in threads]

        return "\n\n".join(res)

    @staticmethod
    def parse(filename: str, blob: Any, img_base64: bool = True, tenant_id: Any = None, layout_recognize: Any = None) -> Any:
        from core.app import audio, email, naive, picture, presentation

        def dummy(prog=None, msg=""):
            pass

        FACTORY = {ParserType.PRESENTATION.value: presentation, ParserType.PICTURE.value: picture, ParserType.AUDIO.value: audio, ParserType.EMAIL.value: email}
        parser_config = {"chunk_token_num": 16096, "delimiter": "\n!?;。；！？", "layout_recognize": layout_recognize or "Plain Text"}
        kwargs = {"lang": "Chinese", "callback": dummy, "parser_config": parser_config, "from_page": 0, "to_page": MAXIMUM_PAGE_NUMBER, "tenant_id": tenant_id}
        file_type = filename_type(filename)
        if img_base64 and file_type == FileType.VISUAL.value:
            return GptV4.image2base64(blob)
        cks = FACTORY.get(FileService.get_parser(file_type, filename, ""), naive).chunk(filename, blob, **kwargs)
        return f"\n -----------------\nFile: {filename}\nContent as following: \n" + "\n".join([ck["content_with_weight"] for ck in cks])

    @staticmethod
    def get_parser(doc_type: str, filename: str, default: str) -> str:
        if doc_type == FileType.VISUAL:
            return ParserType.PICTURE.value
        if doc_type == FileType.AURAL:
            return ParserType.AUDIO.value
        if re.search(r"\.(ppt|pptx|pages)$", filename, re.IGNORECASE):
            return ParserType.PRESENTATION.value
        if re.search(r"\.(msg|eml)$", filename, re.IGNORECASE):
            return ParserType.EMAIL.value
        return default

    @staticmethod
    def get_blob(user_id, location):
        bname = f"{user_id}-downloads"
        return settings.STORAGE_IMPL.get(bname, location)

    @staticmethod
    def put_blob(user_id, location, blob):
        bname = f"{user_id}-downloads"
        return settings.STORAGE_IMPL.put(bname, location, blob)

    @classmethod
    def delete_docs(cls, db: Session, doc_ids: Sequence[str], tenant_id: str, *, delete_preconditions: dict[str, DocumentDeletePrecondition] | None = None) -> str:
        if delete_preconditions is None:
            root_folder = FileService.get_root_folder(db, tenant_id)
            pf_id = root_folder["id"]
            FileService.init_knowledgebase_docs(db, pf_id, tenant_id)
        elif any(doc_id not in delete_preconditions for doc_id in doc_ids):
            raise ValueError("Conditional deletion requires a precondition for every document")
        errors = ""
        kb_table_num_map = {}
        for doc_id in doc_ids:
            try:
                doc = DocumentService.get_by_id(db, doc_id)
                if not doc:
                    if delete_preconditions is not None:
                        continue
                    raise Exception("Document not found!")
                tenant_id = DocumentService.get_tenant_id(db, doc_id)
                if not tenant_id:
                    raise Exception("Tenant not found!")

                # 在删除文档前保存需要的属性，避免访问已删除对象
                doc_parser = doc.parser_id
                kb_id = doc.kb_id

                if delete_preconditions is None:
                    if not DocumentService.remove_document(db, doc, tenant_id):
                        raise Exception("Database error (Document removal)!")
                elif not DocumentService.remove_document(db, doc, tenant_id, precondition=delete_preconditions[doc_id]):
                    # A changed snapshot must not trigger parser/table cleanup.
                    continue

                if doc_parser == ParserType.TABLE:
                    if kb_id not in kb_table_num_map:
                        counts = DocumentService.count_by_kb_id(db, kb_id=kb_id, keywords="", run_status=[TaskStatus.DONE], types=[])
                        kb_table_num_map[kb_id] = counts
                    kb_table_num_map[kb_id] -= 1
                    if kb_table_num_map[kb_id] <= 0:
                        KnowledgebaseService.delete_field_map(db, kb_id)
            except Exception as e:
                errors += str(e)

        return errors

    @staticmethod
    def _validate_url_for_crawl(url: str) -> tuple[str, str]:
        return assert_url_is_safe(url, allowed_schemes=FileService._ALLOWED_CRAWL_SCHEMES)

    @staticmethod
    def _resolve_safe_crawl_url(url: str) -> tuple[str, dict[str, str]]:
        """Validate and DNS-pin every redirect before the browser crawl."""
        current_url = url
        current_hostname, current_ip = FileService._validate_url_for_crawl(current_url)
        host_pins = {current_hostname: current_ip}

        for redirect_count in range(FileService._MAX_CRAWL_REDIRECTS + 1):
            try:
                with pin_dns(current_hostname, current_ip):
                    response = requests.get(current_url, timeout=10, allow_redirects=False)
            except requests.RequestException as exc:
                raise ValueError("Failed to fetch the validated URL.") from exc

            try:
                status_code = response.status_code
                location = response.headers.get("Location")
            finally:
                response.close()

            if status_code not in FileService._REDIRECT_STATUS_CODES or not location:
                if status_code >= 400:
                    raise ValueError(f"URL returned HTTP {status_code}.")
                return current_url, host_pins
            if redirect_count >= FileService._MAX_CRAWL_REDIRECTS:
                break

            next_url = urljoin(current_url, location)
            current_hostname, current_ip = FileService._validate_url_for_crawl(next_url)
            host_pins[current_hostname] = current_ip
            current_url = next_url

        raise ValueError(f"Exceeded {FileService._MAX_CRAWL_REDIRECTS} redirects while fetching URL.")

    @staticmethod
    async def upload_infos(
        db: AsyncSession,
        user_id: str,
        files: Sequence[Any] | None,
        url: str | None = None,
    ) -> dict[str, Any] | list[dict[str, Any]]:
        """Share validation and descriptor shape across runtime upload gateways."""
        file_objs = list(files or [])
        if file_objs and url is not None:
            raise UploadInfoArgumentError("Provide either multipart file(s) or ?url=..., not both.")
        if not file_objs and not (url and url.strip()):
            raise UploadInfoArgumentError("Missing input: provide multipart file(s) or url")
        if any(not getattr(file, "filename", "") for file in file_objs):
            raise UploadInfoArgumentError("No file selected: every file field must have a filename.")

        results: list[dict[str, Any]] = []
        pending: asyncio.Task[dict[str, Any]] | None = None
        try:
            for file in file_objs or [None]:
                # Cancellation must not abandon a still-running storage thread.
                pending = asyncio.create_task(FileService.upload_info(db, user_id, file, url if file is None else None))
                results.append(await asyncio.shield(pending))
                pending = None
        except BaseException as exc:
            if pending is not None and isinstance(exc, asyncio.CancelledError):
                try:
                    results.append(await FileService._drain_runtime_task(pending))
                except Exception:
                    logging.exception("Cancelled runtime upload failed while draining its write")
            if results:
                compensation = asyncio.create_task(asyncio.to_thread(FileService._remove_runtime_blobs, user_id, [item["id"] for item in results]))
                await FileService._drain_runtime_task(compensation)
            if isinstance(exc, ValueError):
                raise UploadInfoArgumentError(str(exc)) from exc
            raise
        return results[0] if len(results) == 1 else results

    @staticmethod
    async def _drain_runtime_task(task: Awaitable[Any]) -> Any:
        """Drain compensation/in-flight writes even if the request is cancelled again."""
        while True:
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                if getattr(task, "cancelled", lambda: False)():
                    raise

    @staticmethod
    def _remove_runtime_blobs(user_id: str, locations: list[str]) -> None:
        """Compensate only keys allocated by this upload; never touch historical files."""
        failed = False
        keys = [key for location in locations for key in (location, FileService._runtime_descriptor_key(location))]
        for location in keys:
            try:
                bucket = f"{user_id}-downloads"
                receipt = settings.STORAGE_IMPL.rm(bucket, location)
                if receipt is False or settings.STORAGE_IMPL.obj_exist(bucket, location) is not False:
                    failed = True
            except Exception:
                logging.exception("Runtime upload compensation failed")
                failed = True
        if failed:
            raise UploadInfoCleanupError("Upload failed; cleanup of runtime files could not be confirmed.")

    @staticmethod
    def _runtime_descriptor_key(location: str) -> str:
        return f"{location}.upload.json"

    @staticmethod
    def _put_runtime_object(user_id: str, location: str, blob: bytes) -> None:
        receipt = FileService.put_blob(user_id, location, blob)
        # Adapter receipts differ: False is always failure; None requires readback.
        if receipt is False or (receipt is None and not settings.STORAGE_IMPL.obj_exist(f"{user_id}-downloads", location)):
            raise RuntimeError("Failed to store uploaded file.")

    @staticmethod
    def store_runtime_file(owner_id: str, filename: str, blob: bytes, mime_type: str | None, origin: dict[str, Any] | None = None) -> dict[str, Any]:
        """Keep a file in the owner's runtime namespace: what a user attaches, and what a tool makes for them.

        ``origin`` is the run a tool made the file in. It is written here, with the file, because it is what
        later lets a viewer of that shared run read the file: a record the server made, not a request's claim.
        """
        # Random, where other IDs here are time-based: with a share token, knowing the ID is part of reading the file.
        location = uuid4().hex
        descriptor: dict[str, Any] = {
            "id": location,
            "name": filename,
            "size": len(blob),
            "extension": filename.split(".")[-1].lower(),
            "mime_type": mime_type or "application/octet-stream",
            "created_by": owner_id,
            "created_at": time.time(),
            "preview_url": None,
        }
        if origin is not None:
            descriptor["origin"] = origin
        try:
            FileService._put_runtime_object(owner_id, location, blob)
            FileService._put_runtime_object(owner_id, FileService._runtime_descriptor_key(location), json.dumps(descriptor, ensure_ascii=False).encode())
        except Exception:
            FileService._remove_runtime_blobs(owner_id, [location])
            raise
        return descriptor

    @staticmethod
    def resolve_runtime_upload(owner_id: str, location: str) -> dict[str, Any]:
        """Restore one descriptor without accepting a caller-selected namespace."""
        if not isinstance(location, str) or not re.fullmatch(r"[0-9a-f]{32}", location):
            raise RuntimeAttachmentError("Attachment is missing or unavailable to this user.")
        key = FileService._runtime_descriptor_key(location)
        bucket = f"{owner_id}-downloads"
        if not settings.STORAGE_IMPL.obj_exist(bucket, key) or not settings.STORAGE_IMPL.obj_exist(bucket, location):
            raise RuntimeAttachmentError("Attachment is missing or unavailable to this user.")
        return FileService._parse_runtime_descriptor(owner_id, location, FileService.get_blob(owner_id, key))

    @staticmethod
    def _parse_runtime_descriptor(owner_id: str, location: str, raw: bytes | str | None) -> dict[str, Any]:
        """Validate server-written authority independently of payload availability."""
        try:
            descriptor = json.loads(raw)
            valid = (
                isinstance(descriptor, dict)
                and descriptor.get("id") == location
                and descriptor.get("created_by") == owner_id
                and all(isinstance(descriptor.get(field), str) for field in ("name", "mime_type", "extension"))
                and type(descriptor.get("size")) is int
                and descriptor["size"] >= 0
                and isinstance(descriptor.get("created_at"), (int, float))
                and descriptor.get("preview_url") is None
            )
        except (ValueError, TypeError):
            valid = False
        if not valid:
            raise RuntimeAttachmentError("Attachment is missing or unavailable to this user.")
        return descriptor

    @staticmethod
    def remove_runtime_uploads(owner_id: str, locations: list[str]) -> None:
        """Remove trusted, unreferenced uploads, keeping descriptors until blobs are gone.

        The caller must check remaining session references. Missing or invalid
        descriptors confer no deletion authority; never fall back to client metadata.
        A descriptor whose payload was already removed remains usable on retry.
        """
        bucket = f"{owner_id}-downloads"
        try:
            if not locations:
                return
            storage = settings.STORAGE_IMPL
            reader = getattr(storage, "get_bytes", None)
            if not callable(reader):
                raise RuntimeUploadCleanupError("Storage does not support confirmed session upload cleanup.")
            for location in dict.fromkeys(locations):
                if not isinstance(location, str) or not re.fullmatch(r"[0-9a-f]{32}", location):
                    continue
                key = FileService._runtime_descriptor_key(location)
                # Legacy obj_exist() can return False on transport errors. Only
                # a strict reader's explicit not-found result proves absence.
                raw = reader(bucket, key)
                if raw is None:
                    continue
                try:
                    FileService._parse_runtime_descriptor(owner_id, location, raw)
                except RuntimeAttachmentError:
                    continue
                for object_key in (location, key):
                    receipt = storage.rm(bucket, object_key)
                    if receipt is False or reader(bucket, object_key) is not None:
                        raise RuntimeUploadCleanupError("Session upload cleanup could not be confirmed; retry deletion.")
        except RuntimeUploadCleanupError:
            raise
        except Exception as exc:
            raise RuntimeUploadCleanupError("Session upload cleanup could not be confirmed; retry deletion.") from exc

    @staticmethod
    async def resolve_runtime_uploads(owner_id: str, file_ids: list[str]) -> list[dict[str, Any]]:
        """Restore server-written descriptors from the authenticated owner's namespace."""
        return await asyncio.to_thread(lambda: [FileService.resolve_runtime_upload(owner_id, location) for location in dict.fromkeys(file_ids)])

    @staticmethod
    def resolve_runtime_file_reference(owner_id: str, value: Any) -> dict[str, Any] | None:
        """Match Excel's file-value forms without classifying ordinary objects."""
        while isinstance(value, list) and value:
            value = value[0]
        if isinstance(value, dict):
            location = value.get("id") or value.get("file_id")
            if location:
                return FileService.resolve_runtime_upload(owner_id, location)
        return None

    @staticmethod
    def validate_agent_file_inputs(owner_id: str, inputs: dict[str, Any], dsl: str | dict[str, Any]) -> None:
        """Preflight actual DSL file consumers, independently of client type labels."""
        parsed = json.loads(dsl) if isinstance(dsl, str) else dsl
        components = parsed.get("components", {})
        for component in components.values():
            obj = component.get("obj", {})
            field = {"ExcelProcessor": "input_files", "PipelineChunker": "inputs"}.get(obj.get("component_name"))
            if not field:
                continue
            for expression in obj.get("params", {}).get(field, []) or []:
                expression = expression.strip("{").strip("}").strip(" ").strip("{").strip("}")
                if "@" not in expression:
                    continue
                component_id, variable = expression.split("@")
                source = components.get(component_id, {}).get("obj", {})
                if source.get("component_name") not in {"Begin", "UserFillUp"}:
                    continue
                root, _, path = variable.partition(".")
                definition = inputs.get(root)
                if not isinstance(definition, dict):
                    continue
                value = get_variable_param_value(definition.get("value"), path)
                if field == "inputs" and isinstance(value, list):
                    for entry in value:
                        FileService.resolve_runtime_file_reference(owner_id, entry)
                else:
                    FileService.resolve_runtime_file_reference(owner_id, value)

    @staticmethod
    async def resolve_agent_runtime_inputs(
        owner_id: str, files: list[Any] | None, inputs: dict[str, Any] | None, *, dsl: str | dict[str, Any] | None = None
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Replace client file metadata/authority with owner-bound descriptors."""

        async def restore(values: list[Any]) -> list[dict[str, Any]]:
            if any(not isinstance(value, dict) or not isinstance(value.get("id"), str) for value in values):
                raise RuntimeAttachmentError("Attachment is missing or unavailable to this user.")
            return await FileService.resolve_runtime_uploads(owner_id, [value["id"] for value in values])

        restored_files = await restore(files or [])
        restored_inputs = dict(inputs or {})
        for key, definition in restored_inputs.items():
            if not isinstance(definition, dict) or not isinstance(definition.get("type"), str) or "file" not in definition["type"].lower():
                continue
            value = definition.get("value")
            if value is None and definition.get("optional"):
                continue
            restored = await restore(value if isinstance(value, list) else [value])
            restored_inputs[key] = {**definition, "value": restored if isinstance(value, list) else restored[0]}
        if dsl is not None:
            await asyncio.to_thread(FileService.validate_agent_file_inputs, owner_id, restored_inputs, dsl)
        return restored_files, restored_inputs

    @staticmethod
    async def upload_info(
        db: AsyncSession,
        user_id: str,
        file: Any | None,
        url: str | None = None,
    ) -> dict[str, Any]:
        """
        上传文件或从URL下载内容

        Args:
            db: 数据库会话（用于健康检查）
            user_id: 用户ID
            file: 文件对象（可以是 FastAPI UploadFile 或普通文件对象，也可以是 None）
            url: URL地址（可选），用于爬取网页内容
        """

        # PDF 修复（CPU）+ 存储写入（同步 HTTP）都不持有 Session，整体在工作线程执行
        def structured(filename: str, filetype: str, blob: bytes, content_type: str) -> dict[str, Any]:
            nonlocal user_id
            if filetype == FileType.PDF.value:
                blob = read_potential_broken_pdf(blob)

            return FileService.store_runtime_file(user_id, filename, blob, content_type)

        if url:
            current_url, host_pins = await asyncio.to_thread(FileService._resolve_safe_crawl_url, url)

            from crawl4ai import AsyncWebCrawler, BrowserConfig, CrawlerRunConfig, CrawlResult, DefaultMarkdownGenerator, PruningContentFilter

            filename = re.sub(r"\?.*", "", url.split("/")[-1])

            network = SafeCrawlNetwork(host_pins)
            # Unrouted browser traffic (workers, sockets, background requests)
            # falls back to an owned, bound but non-listening loopback socket.
            # Python fulfills each HTTP request through its DNS-pinned relay.
            with socket.socket() as denied_proxy:
                denied_proxy.bind(("127.0.0.1", 0))
                browser_config = BrowserConfig(
                    headless=True,
                    verbose=False,
                    ignore_https_errors=False,
                    proxy_config={"server": f"http://127.0.0.1:{denied_proxy.getsockname()[1]}"},
                    extra_args=["--proxy-bypass-list=<-loopback>", "--host-resolver-rules=MAP * ~NOTFOUND", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"],
                )
                crawler = AsyncWebCrawler(config=browser_config)
                crawler.crawler_strategy.set_hook("on_page_context_created", network.install)
                async with crawler:
                    crawler_config = CrawlerRunConfig(markdown_generator=DefaultMarkdownGenerator(content_filter=PruningContentFilter()), pdf=True, screenshot=False)
                    page: CrawlResult = await crawler.arun(url=current_url, config=crawler_config)

            if network.blocked:
                raise ValueError("URL crawl blocked an unsafe or unavailable network request.")

            if not page.success or (page.status_code is not None and page.status_code >= 400):
                raise ValueError("Failed to crawl the validated URL.")
            headers = page.response_headers or {}
            if page.pdf:
                if filename.split(".")[-1].lower() != "pdf":
                    filename += ".pdf"
                return await asyncio.to_thread(structured, filename, "pdf", page.pdf, "application/pdf")

            if page.markdown is None:
                raise ValueError("URL crawl returned no content.")
            return await asyncio.to_thread(structured, filename, "html", str(page.markdown).encode("utf-8"), headers.get("content-type", "text/html"))

        # 处理文件上传
        if hasattr(file, "read"):
            # 支持异步和同步读取
            if asyncio.iscoroutinefunction(file.read):
                file_content = await file.read()
            else:
                file_content = file.read()
        else:
            raise ValueError("Invalid file object")

        await db.run_sync(lambda s: DocumentService.check_doc_health(s, user_id, file.filename))  # TODO(async-phase4)
        return await asyncio.to_thread(structured, file.filename, filename_type(file.filename), file_content, file.content_type)

    @staticmethod
    def get_files(files: list[dict[str, Any]] | None, raw: bool = False, layout_recognize: str | None = None) -> list[str] | tuple[list[str], list[bytes]]:
        if not files:
            return ([], []) if raw else []

        def image_to_base64(file: dict[str, Any]) -> str:
            return "data:{};base64,{}".format(file["mime_type"], base64.b64encode(FileService.get_blob(file["created_by"], file["id"])).decode("utf-8"))

        with ThreadPoolExecutor(max_workers=5) as exe:
            threads = []
            imgs = []
            for file in files:
                if file["mime_type"].find("image") >= 0:
                    if raw:
                        imgs.append(FileService.get_blob(file["created_by"], file["id"]))
                    else:
                        threads.append(exe.submit(image_to_base64, file))
                    continue
                threads.append(exe.submit(FileService.parse, file["name"], FileService.get_blob(file["created_by"], file["id"]), True, file["created_by"], layout_recognize))

            results = [th.result() for th in threads]

        return (results, imgs) if raw else results
