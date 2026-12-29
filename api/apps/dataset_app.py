import os
import pathlib
import warnings
from io import BytesIO
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, status
from fastapi import File as Fe
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from api.apps import manager
from api.constants import NAME_LENGTH_LIMIT
from api.db import FileType
from api.db.db_models import Document, User, get_db
from api.db.services import duplicate_name
from api.db.services.document_ingest_service import IngestError, ingest_documents_sync, writable_kb
from api.db.services.document_service import DocumentService
from api.db.services.file2document_service import File2DocumentService
from api.db.services.file_service import FileService
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.db.services.user_service import TenantService
from api.utils.api_utils import construct_error_response, construct_json_result, convert_datetime_to_str
from api.utils.file_utils import filename_type, thumbnail
from api.utils.tenant_utils import ensure_tenant_model_id_for_params
from common import settings
from common.constants import ParserType, RetCode, StatusEnum, TaskStatus
from common.misc_utils import get_uuid

MAXIMUM_OF_UPLOADING_FILES = 256

router = APIRouter()


class CreateDatasetRequest(BaseModel):
    name: str = Field(..., description="数据集名称")


class UpdateDatasetRequest(BaseModel):
    name: str | None = Field(None, description="数据集名称")
    embedding_model_id: str | None = Field(None, description="嵌入模型ID")
    chunk_method: str | None = Field(None, description="分块方法")
    photo: str | None = Field(None, description="图片")
    layout_recognize: bool | None = Field(None, description="布局识别")
    language: str | None = Field(None, description="语言")
    description: str | None = Field(None, description="描述")
    permission: str | None = Field(None, description="权限")
    token_num: int | None = Field(None, description="令牌数量")
    template_type: str | None = Field(None, description="模板类型")
    chunk_num: int | None = Field(None, description="分块数量")


class UploadDocumentsRequest(BaseModel):
    files: list[UploadFile] = Field(..., description="上传的文件")


class UpdateDocumentRequest(BaseModel):
    name: str | None = Field(None, description="文件名")
    enable: str | None = Field(None, description="是否启用")
    template_type: str | None = Field(None, description="模板类型")


class ParseDocumentsRequest(BaseModel):
    doc_ids: list[str] | None = Field(None, description="文件ID列表")


# ------------------------------ create a dataset ---------------------------------------


@router.post("/", summary="创建数据集", response_description="成功创建数据集")
def create_dataset(request_body: CreateDatasetRequest, req: Request, db: Session = Depends(get_db), user: User = Depends(manager)) -> Response:
    authorization_token = req.headers.get("Authorization")
    if not authorization_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authorization header is missing.")
    tenant_id = user.id

    dataset_name = request_body.name.strip()

    if not dataset_name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty dataset name")

    dataset_name_length = len(dataset_name)
    if dataset_name_length > NAME_LENGTH_LIMIT:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Dataset name: {dataset_name} with length {dataset_name_length} exceeds {NAME_LENGTH_LIMIT}!")

    if KnowledgebaseService.name_exists(db, name=dataset_name, tenant_id=tenant_id):
        return construct_json_result(code=RetCode.DATA_ERROR, message=f"Dataset name '{dataset_name}' already exists")

    try:
        dataset_id = get_uuid()
        tenant = TenantService.get_by_id(db, tenant_id)
        if not tenant:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found.")
        embd_id = tenant.embd_id

        dataset_data = {
            "id": dataset_id,
            "tenant_id": tenant_id,
            "created_by": tenant_id,
            "name": dataset_name,
            "embd_id": embd_id,
        }
        dataset_data = ensure_tenant_model_id_for_params(db, tenant_id, dataset_data)

        try:
            if not KnowledgebaseService.save(db, **dataset_data):
                return construct_json_result(code=RetCode.OPERATING_ERROR, message="Failed to create dataset")
        except IntegrityError as exc:
            if KnowledgebaseService.is_name_conflict(exc):
                return construct_json_result(code=RetCode.DATA_ERROR, message=f"Dataset name '{dataset_name}' already exists")
            raise

        return construct_json_result(code=RetCode.SUCCESS, data={"dataset_name": dataset_name, "dataset_id": dataset_id})
    except Exception as e:
        return construct_error_response(e)


# -----------------------------list datasets-------------------------------------------------------


@router.get("/", summary="列出数据集", response_description="成功列出数据集")
def list_datasets(offset: int = 0, count: int = -1, orderby: str = "create_time", desc: bool = True, db: Session = Depends(get_db), user=Depends(manager)):
    """
    列出当前用户可以访问的数据集。

    参数:
    - offset (int): 偏移量，默认值为0。
    - count (int): 返回数据集的数量，默认值为-1表示返回所有。
    - orderby (str): 排序字段，默认值为"create_time"。
    - desc (bool): 是否降序排列，默认值为True。

    返回:
    - JSON: 数据集列表的JSON响应。
    """
    try:
        tenants = TenantService.get_joined_tenants_by_user_id(db, user.id)
        datasets = KnowledgebaseService.get_by_tenant_ids_by_offset(db, [m.tenant_id for m in tenants], user.id, offset, count, orderby, desc)
        # 将 `datetime` 对象转换为字符串格式
        datasets = [convert_datetime_to_str(dataset) for dataset in datasets]
        return construct_json_result(data=datasets, code=RetCode.SUCCESS, message="List datasets successfully!")
    except Exception as e:
        return construct_error_response(e)


# ---------------------------------delete a dataset ----------------------------


@router.delete("/{dataset_id}", summary="删除数据集", response_description="成功删除数据集")
def remove_dataset(dataset_id: str, db: Session = Depends(get_db), user=Depends(manager)):
    """
    删除指定的数据集。

    参数:
    - dataset_id (str): 数据集ID。

    返回:
    - JSON: 删除操作的结果。
    """
    try:
        datasets = KnowledgebaseService.query(db, created_by=user.id, id=dataset_id)

        if not datasets:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="The dataset cannot be found for your current account.")

        for doc in DocumentService.query(db, kb_id=dataset_id):
            if not DocumentService.remove_document(db, doc, datasets[0].tenant_id):
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="There was an error during the document removal process. Please check the status of the RAGFlow server and try the removal again.",
                )

        if not KnowledgebaseService.delete_by_id(db, dataset_id):
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="There was an error during the dataset removal process. Please check the status of the RAGFlow server and try the removal again.",
            )

        return construct_json_result(code=RetCode.SUCCESS, message=f"Remove dataset: {dataset_id} successfully")
    except Exception as e:
        return construct_error_response(e)


# ------------------------------ get details of a dataset ----------------------------------------


@router.get("/{dataset_id}", summary="获取数据集详情", response_description="成功获取数据集详情")
def get_dataset(dataset_id: str, db: Session = Depends(get_db), user: User = Depends(manager)) -> Response:
    """
    获取指定数据集的详细信息。

    参数:
    - dataset_id (str): 数据集ID。

    返回:
    - JSON: 数据集详细信息的JSON响应。
    """
    try:
        if not KnowledgebaseService.accessible(db, dataset_id, user.id):
            return construct_json_result(data=False, message="No authorization.", code=RetCode.OPERATING_ERROR)
        dataset = KnowledgebaseService.get_detail(db, dataset_id)
        if not dataset:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Can't find this dataset!")

        dataset_dict = convert_datetime_to_str(dataset)
        return construct_json_result(data=dataset_dict, code=RetCode.SUCCESS)
    except Exception as e:
        return construct_error_response(e)


# ------------------------------ update a dataset --------------------------------------------


@router.put("/{dataset_id}", summary="更新数据集", response_description="成功更新数据集")
def update_dataset(dataset_id: str, request_body: UpdateDatasetRequest, db: Session = Depends(get_db), user: User = Depends(manager)) -> Response:
    req = request_body.model_dump(exclude_unset=True)
    try:
        # 请求不能为空
        if not req:
            return construct_json_result(code=RetCode.DATA_ERROR, message="Please input at least one parameter that you want to update!")

        # 检查是否可以找到数据集
        if not KnowledgebaseService.query(db, created_by=user.id, id=dataset_id):
            return construct_json_result(message="Only the owner of knowledgebase is authorized for this operation!", code=RetCode.OPERATING_ERROR)

        dataset = KnowledgebaseService.get_by_id(db, dataset_id)
        if not dataset:
            return construct_json_result(code=RetCode.DATA_ERROR, message="This dataset cannot be found!")

        # 检查名称是否重复
        if "name" in req:
            name = (req["name"] or "").strip()
            if not name:
                return construct_json_result(code=RetCode.DATA_ERROR, message="Empty dataset name")
            req["name"] = name
            if KnowledgebaseService.name_exists(db, name=name, tenant_id=dataset.tenant_id, exclude_id=dataset.id):
                return construct_json_result(code=RetCode.DATA_ERROR, message=f"Dataset name '{name}' already exists")

        dataset_updating_data = {}
        chunk_num = req.get("chunk_num")

        # 更新嵌入模型ID
        if req.get("embedding_model_id"):
            if chunk_num == 0:
                dataset_updating_data["embd_id"] = req["embedding_model_id"]
            else:
                return construct_json_result(code=RetCode.DATA_ERROR, message="You have already parsed the document in this dataset, so you cannot change the embedding model.")

        # 更新分块方法
        if "chunk_method" in req:
            type_value = req["chunk_method"]
            if is_illegal_value_for_enum(type_value, ParserType):
                return construct_json_result(message=f"Illegal value {type_value} for 'chunk_method' field.", code=RetCode.DATA_ERROR)
            if chunk_num != 0:
                return construct_json_result(code=RetCode.DATA_ERROR, message="You have already parsed the document in this dataset, so you cannot change the chunk method.")
            dataset_updating_data["parser_id"] = req["template_type"]

        # 更新头像
        if req.get("photo"):
            dataset_updating_data["avatar"] = req["photo"]

        # 更新布局识别
        if "layout_recognize" in req:
            if "parser_config" not in dataset_updating_data:
                dataset_updating_data["parser_config"] = {}
            dataset_updating_data["parser_config"]["layout_recognize"] = req["layout_recognize"]

        # 更新其他字段
        for key in ["name", "language", "description", "permission", "id", "token_num"]:
            if key in req:
                dataset_updating_data[key] = req.get(key)
        dataset_updating_data = ensure_tenant_model_id_for_params(db, user.id, dataset_updating_data)

        # 更新数据集
        try:
            if not KnowledgebaseService.update_by_id(db, dataset.id, dataset_updating_data):
                return construct_json_result(code=RetCode.OPERATING_ERROR, message="Failed to update dataset")
        except IntegrityError as exc:
            db.rollback()
            if "name" in req and KnowledgebaseService.is_name_conflict(exc):
                return construct_json_result(code=RetCode.DATA_ERROR, message=f"Dataset name '{req['name']}' already exists")
            raise

        dataset = KnowledgebaseService.get_by_id(db, dataset.id)
        if not dataset:
            return construct_json_result(code=RetCode.DATA_ERROR, message="Failed to get the dataset using the dataset ID.")

        dataset_dict = dataset.to_dict()
        dataset_dict = convert_datetime_to_str(dataset_dict)

        return construct_json_result(data=dataset_dict, code=RetCode.SUCCESS)
    except Exception as e:
        return construct_error_response(e)


# ----------------------------upload files-----------------------------------------------------


@router.post("/{dataset_id}/documents/", summary="上传文件", response_description="成功上传文件")
async def upload_documents(
    dataset_id: str,  # 数据集ID，用于指定上传的文件所属的数据集
    files: list[UploadFile] = Fe(...),  # 上传的文件，可以是单个或多个
    db: Session = Depends(get_db),  # 依赖注入数据库会话
    user=Depends(manager),  # 依赖注入当前用户信息
):
    if not files:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="There is no file!")

    # 检查上传文件的数量是否超过限制
    num_file_objs = len(files)
    if num_file_objs > MAXIMUM_OF_UPLOADING_FILES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=f"You try to upload {num_file_objs} files, which exceeds the maximum number of uploading files: {MAXIMUM_OF_UPLOADING_FILES}"
        )

    # 根据数据集ID获取数据集信息
    dataset = KnowledgebaseService.get_by_id(db, dataset_id)
    if not dataset:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Can't find this dataset")

    if not KnowledgebaseService.accessible(db, dataset_id, user.id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No authorization.")
    if user.id == dataset.tenant_id:
        root_folder = FileService.get_root_folder(db, dataset.tenant_id)
        FileService.init_knowledgebase_docs(db, root_folder["id"], dataset.tenant_id)
    kb_root_folder = FileService.get_kb_folder(db, dataset.tenant_id)
    # 创建一个新的文件夹，用于存储上传到该数据集的文件
    kb_folder = FileService.new_a_file_from_kb(db, dataset.tenant_id, dataset.name, kb_root_folder["id"])

    err = []
    MAX_FILE_NUM_PER_USER = int(os.environ.get("MAX_FILE_NUM_PER_USER", 0))
    uploaded_docs_json = []

    # 遍历上传的每个文件进行处理
    for file in files:
        try:
            # 检查是否超过单个用户可上传文件的数量限制
            if MAX_FILE_NUM_PER_USER > 0 and DocumentService.get_doc_count(db, dataset.tenant_id) >= MAX_FILE_NUM_PER_USER:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="exceed the maximum file number of a free user")

            # 生成文件名，避免重复
            filename = duplicate_name(DocumentService.query, db=db, name=file.filename, kb_id=dataset.id)
            # 获取文件类型
            filetype = filename_type(filename)
            # 如果文件类型不受支持，则返回错误
            if filetype == FileType.OTHER.value:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="This type of file has not been supported yet!")

            # 生成文件在存储系统中的唯一位置
            location = filename
            while settings.STORAGE_IMPL.obj_exist(dataset_id, location):
                location += "_"

            # 读取文件内容并上传到存储系统
            blob = await file.read()

            if blob == b"":
                warnings.warn(f"[WARNING]: The content of the file {filename} is empty.", stacklevel=2)

            settings.STORAGE_IMPL.put(dataset_id, location, blob)

            # 构建文档数据库记录的字典
            doc = {
                "id": get_uuid(),
                "kb_id": dataset.id,
                "parser_id": dataset.parser_id,
                "pipeline_id": dataset.pipeline_id,
                "parser_config": dataset.parser_config,
                "created_by": user.id,
                "type": filetype,
                "name": filename,
                "location": location,
                "size": len(blob),
                "thumbnail": thumbnail(filename, blob),
            }
            # 插入文档记录到数据库
            DocumentService.insert(db, doc)

            # 在知识库文件夹中添加文件记录
            FileService.add_file_from_kb(db, doc, kb_folder["id"], dataset.tenant_id, actor_id=user.id)
            uploaded_docs_json.append(doc)
        except Exception as e:
            # 记录处理过程中出现的错误
            err.append(file.filename + ": " + str(e))

    # 如果有错误发生，则返回错误信息
    if err:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="\n".join(err))

    # 返回成功响应，包含上传文件的信息
    return construct_json_result(data=uploaded_docs_json, code=RetCode.SUCCESS)


# Register the literal DELETE documents/status before DELETE documents/{document_id}.


def _change_parsing_status(db: Session, dataset_id: str, doc_ids: list[str], user: User, run: TaskStatus) -> Response:
    # The private batch API uses [] for all documents. Resolve that selection
    # only after authorization. Ingestion revalidates each binding under lock.
    if not doc_ids:
        if writable_kb(db, dataset_id, user.id) is None:
            return construct_json_result(code=RetCode.AUTHENTICATION_ERROR, message="Document selection unavailable or not writable.")
        doc_ids = list(db.scalars(select(Document.id).where(Document.kb_id == dataset_id).order_by(Document.id)))
    try:
        result = ingest_documents_sync(db, doc_ids, user.id, run.value, clear=True, dataset_id=dataset_id)
    except IngestError as exc:
        return construct_json_result(code=exc.code, message=str(exc), data=exc.result)
    return construct_json_result(data=result)


@router.post("/{dataset_id}/documents/{document_id}/status", summary="开始解析文件", response_description="成功开始解析文件")
def parse_document(dataset_id: str, document_id: str, db: Session = Depends(get_db), user: User = Depends(manager)) -> Response:
    return _change_parsing_status(db, dataset_id, [document_id], user, TaskStatus.RUNNING)


@router.post("/{dataset_id}/documents/status", summary="开始解析多个文件", response_description="成功开始解析多个文件")
def parse_documents(dataset_id: str, doc_ids: list[str], db: Session = Depends(get_db), user: User = Depends(manager)) -> Response:
    return _change_parsing_status(db, dataset_id, doc_ids, user, TaskStatus.RUNNING)


@router.delete("/{dataset_id}/documents/{document_id}/status", summary="停止解析文件", response_description="成功停止解析文件")
def stop_parsing_document(dataset_id: str, document_id: str, db: Session = Depends(get_db), user: User = Depends(manager)) -> Response:
    return _change_parsing_status(db, dataset_id, [document_id], user, TaskStatus.CANCEL)


@router.delete("/{dataset_id}/documents/status", summary="停止解析多个文件", response_description="成功停止解析多个文件")
def stop_parsing_documents(dataset_id: str, doc_ids: list[str], db: Session = Depends(get_db), user: User = Depends(manager)) -> Response:
    return _change_parsing_status(db, dataset_id, doc_ids, user, TaskStatus.CANCEL)


@router.get("/{dataset_id}/documents/{document_id}/status", summary="显示文件解析状态", response_description="成功显示文件解析状态")
def show_parsing_status(dataset_id: str, document_id: str, db: Session = Depends(get_db), user: User = Depends(manager)) -> Response:
    if not KnowledgebaseService.accessible(db, kb_id=dataset_id, user_id=user.id):
        return construct_json_result(code=RetCode.AUTHENTICATION_ERROR, message="Document unavailable.")
    document = db.scalar(select(Document).where(Document.id == document_id, Document.kb_id == dataset_id))
    if document is None:
        return construct_json_result(code=RetCode.DATA_ERROR, message="Document unavailable.")
    return construct_json_result(data={"progress": document.progress, "status": TaskStatus(document.run or TaskStatus.UNSTART).name})


@router.delete("/{dataset_id}/documents/{document_id}", summary="删除文件", response_description="成功删除文件")
def delete_document(dataset_id: str, document_id: str, db: Session = Depends(get_db), user: Any = Depends(manager)) -> Response:
    """Validate dataset access and document membership before any deletion side effect."""
    if not KnowledgebaseService.accessible(db, kb_id=dataset_id, user_id=user.id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="No authorization for this dataset.")
    document = DocumentService.get_by_id(db, document_id)
    if not document or document.kb_id != dataset_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found in this dataset.")

    errors = FileService.delete_docs(db, [document_id], user.id)
    if errors:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=errors)
    return construct_json_result(data=True, code=RetCode.SUCCESS)


# ----------------------------list files-----------------------------------------------------


@router.get("/{dataset_id}/documents/", summary="列出文件", response_description="成功列出文件")
def list_documents(dataset_id: str, keywords: str = "", offset: int = 0, count: int = -1, order_by: str = "create_time", descend: bool = True, db: Session = Depends(get_db), user=Depends(manager)):
    if not dataset_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Lack of 'dataset_id'")

    try:
        docs, total = DocumentService.list_documents_in_dataset(db, dataset_id, offset, count, order_by, descend, keywords)

        # 将每个文档的 datetime 字段转换为字符串格式
        serialized_docs = [convert_datetime_to_str(doc) for doc in docs]

        return construct_json_result(data={"total": total, "docs": serialized_docs}, code=RetCode.SUCCESS)
    except Exception as e:
        return construct_error_response(e)


# ----------------------------update: enable rename-----------------------------------------------------


@router.put("/{dataset_id}/documents/{document_id}", summary="更新文件", response_description="成功更新文件")
def update_document(dataset_id: str, document_id: str, request: UpdateDocumentRequest, db: Session = Depends(get_db), user=Depends(manager)):
    req = request.model_dump(exclude_unset=True)
    try:
        legal_parameters = {"name", "enable", "template_type"}
        for key in req.keys():
            if key not in legal_parameters:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"{key} is an illegal parameter.")

        if not req:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Please input at least one parameter that you want to update!")

        dataset = KnowledgebaseService.get_by_id(db, dataset_id)
        if not dataset:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"This dataset {dataset_id} cannot be found!")

        document = DocumentService.get_by_id(db, document_id)
        if not document:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"This document {document_id} cannot be found!")

        updating_data = {}
        if "name" in req:
            new_name = req["name"].strip()
            updating_data["name"] = new_name

            if not new_name:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="There is no new name.")

            if pathlib.Path(new_name.lower()).suffix != pathlib.Path(document.name.lower()).suffix:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="the extension of file can't be changed")

            for d in DocumentService.query(db, name=new_name, kb_id=document.kb_id):
                if d.name == new_name:
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="duplicated document name in the same dataset")

        if "enable" in req:
            enable_value = req["enable"]
            if is_illegal_value_for_enum(enable_value, StatusEnum):
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Illegal value {enable_value} for 'enable' field.")
            updating_data["status"] = enable_value

        if "template_type" in req:
            type_value = req["template_type"]
            if is_illegal_value_for_enum(type_value, ParserType):
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Illegal value {type_value} for 'template_type' field.")
            updating_data["parser_id"] = req["template_type"]

        if not DocumentService.update_by_id(db, document_id, updating_data):
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to update document in the database! Please check the status of RAGFlow server and try again!")

        if "name" in req:
            file_information = File2DocumentService.get_by_document_id(db, document_id)
            if file_information:
                file = FileService.get_by_id(db, file_information[0].file_id)
                FileService.update_by_id(db, file.id, {"name": req["name"]})

        document = DocumentService.get_by_id(db, document_id)
        return construct_json_result(
            data=DocumentService.serialize_document(db, document),
            message="Success",
            code=RetCode.SUCCESS,
        )
    except Exception as e:
        return construct_error_response(e)


# ----------------------------download a file-----------------------------------------------------


@router.get("/{dataset_id}/documents/{document_id}", summary="下载文件", response_description="成功下载文件")
def download_document(dataset_id: str, document_id: str, db: Session = Depends(get_db), user=Depends(manager)):
    try:
        dataset = KnowledgebaseService.get_by_id(db, dataset_id)
        if not dataset:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"This dataset '{dataset_id}' cannot be found!")

        document = DocumentService.get_by_id(db, document_id)
        if not document:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"This document '{document_id}' cannot be found!")

        doc_id, doc_location = File2DocumentService.get_storage_address(db, doc_id=document_id)
        file_stream = settings.STORAGE_IMPL.get(doc_id, doc_location)
        if not file_stream:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="this document is empty")

        file = BytesIO(file_stream)
        # 使用 quote 对文件名进行编码
        encoded_filename = quote(document.name)
        return StreamingResponse(file, media_type="application/octet-stream", headers={"Content-Disposition": f"attachment; filename*=UTF-8''{encoded_filename}"})

    except Exception as e:
        return construct_error_response(e)


def is_illegal_value_for_enum(value, enum_class):
    return value not in enum_class.__members__.values()
