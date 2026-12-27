"""
Dify 兼容的检索接口模块

使用 Pydantic V2 和 Python 3.12+ 语法
"""

import logging
from collections.abc import Callable, Coroutine
from typing import Annotated, Any, Literal, Self

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Discriminator, Field, model_validator
from sqlalchemy.orm import Session

from api.db.db_models import get_db
from api.db.joint_services.tenant_model_service import get_model_config_by_id, get_model_config_by_type_and_name, get_tenant_default_model_by_type
from api.db.services.doc_metadata_service import DocMetadataService
from api.db.services.document_service import DocumentService
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.db.services.llm_service import LLMBundle
from api.identity.principal import Principal
from api.utils.api_utils import build_error_result, current_user, get_json_result
from common import settings
from common.constants import DEFAULT_FUSION_WEIGHTS, LLMType, RetCode
from common.metadata_utils import convert_conditions, meta_filter
from core.app.tag import label_question

logger = logging.getLogger(__name__)


class DifyRetrievalRoute(APIRoute):
    """Keep Dify's error envelope for validation and identity failures."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as error:
                errors = error.errors()
                missing = [str(item["loc"][-1]) for item in errors if item["type"] == "missing" and item["loc"][-1] in {"knowledge_id", "query"}]
                if missing or (len(errors) == 1 and errors[0]["type"] == "missing" and errors[0]["loc"] == ("body",)):
                    message = "required arguments are missing: " + ",".join(missing or ["knowledge_id", "query"])
                else:
                    # Do not echo the submitted query, JSON or credentials.
                    details = "; ".join(".".join(str(part) for part in item["loc"]) + ": " + item["msg"] for item in errors)
                    message = "invalid or malformed arguments: " + details
                return JSONResponse(status_code=400, content={"error_code": int(RetCode.ARGUMENT_ERROR), "error_msg": message})
            except HTTPException as error:
                from api.apps import manager

                if error is not manager.not_authenticated_exception:
                    raise
                return build_error_result(retcode=RetCode.FORBIDDEN, error_msg="API-KEY is invalid or missing!")

        return handle


router = APIRouter(route_class=DifyRetrievalRoute)


# ============================================================================
# 搜索模式模型定义
# ============================================================================


class SparseSearchMode(BaseModel):
    """稀疏检索模式（关键词匹配）"""

    model_config = ConfigDict(frozen=True)

    type: Literal["sparse"] = "sparse"


class DenseSearchMode(BaseModel):
    """密集检索模式（向量相似度）"""

    model_config = ConfigDict(frozen=True)

    type: Literal["dense"] = "dense"


class HybridSearchMode(BaseModel):
    """混合检索模式（稀疏+密集加权融合）"""

    model_config = ConfigDict(validate_assignment=True)

    type: Literal["hybrid"] = "hybrid"
    weight_dense: float = Field(default=0.7, ge=0.0, le=1.0, description="密集检索权重")
    weight_sparse: float = Field(default=0.3, ge=0.0, le=1.0, description="稀疏检索权重")

    @model_validator(mode="after")
    def normalize_weights(self) -> Self:
        """确保权重和为1，自动归一化"""
        total = self.weight_dense + self.weight_sparse
        if total <= 0:
            raise ValueError("hybrid search weights must have a positive sum")
        if abs(total - 1.0) > 1e-6:
            ratio = 1.0 / total
            object.__setattr__(self, "weight_dense", self.weight_dense * ratio)
            object.__setattr__(self, "weight_sparse", self.weight_sparse * ratio)
        return self


class FusionSearchMode(BaseModel):
    """融合检索模式（RRF 排序融合）"""

    model_config = ConfigDict(validate_assignment=True)

    type: Literal["fusion"] = "fusion"
    weights: str = Field(default=DEFAULT_FUSION_WEIGHTS, pattern=r"^\d+\.?\d*,\d+\.?\d*$")

    @model_validator(mode="after")
    def validate_weights_format(self) -> Self:
        """验证并解析 weights 格式"""
        parts = self.weights.split(",")
        if len(parts) != 2:
            raise ValueError("weights 必须包含两个逗号分隔的数值")
        try:
            w1, w2 = float(parts[0].strip()), float(parts[1].strip())
            if w1 < 0 or w2 < 0:
                raise ValueError("权重值不能为负数")
        except ValueError as e:
            raise ValueError(f"weights 格式无效: {e}") from e
        return self


# Python 3.12+ 类型别名语法
type SearchMode = SparseSearchMode | DenseSearchMode | HybridSearchMode | FusionSearchMode

# 使用 Discriminator 实现高效的联合类型解析
# 注意：Discriminator 必须直接与 Union 类型一起使用，不能使用类型别名
SearchModeUnion = Annotated[SparseSearchMode | DenseSearchMode | HybridSearchMode | FusionSearchMode, Discriminator("type")]


# ============================================================================
# 请求/响应模型
# ============================================================================


class RetrievalSetting(BaseModel):
    """检索设置"""

    model_config = ConfigDict(
        populate_by_name=True,
        str_strip_whitespace=True,
    )

    score_threshold: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="相似度阈值，低于此值的结果将被过滤",
    )
    top_k: int = Field(
        default=1024,
        ge=1,
        le=10000,
        description="返回结果的最大数量",
    )


class MetadataCondition(BaseModel):
    """元数据过滤条件"""

    model_config = ConfigDict(extra="allow")

    logic: Literal["and", "or"] = Field(default="and", description="条件逻辑运算符")
    conditions: list[dict[str, Any]] = Field(default_factory=list, description="过滤条件列表")


class RetrievalRequest(BaseModel):
    """检索请求模型"""

    model_config = ConfigDict(
        populate_by_name=True,
        str_strip_whitespace=True,
        json_schema_extra={
            "examples": [
                {
                    "knowledge_id": "kb_123456",
                    "query": "什么是机器学习？",
                    "use_kg": False,
                    "retrieval_setting": {"score_threshold": 0.5, "top_k": 10},
                }
            ]
        },
    )

    knowledge_id: str = Field(..., min_length=1, description="知识库ID")
    query: str = Field(..., min_length=1, description="查询问题")
    use_kg: bool = Field(default=False, description="是否使用知识图谱增强检索")
    retrieval_setting: RetrievalSetting = Field(
        default_factory=RetrievalSetting,
        description="检索设置",
    )
    metadata_condition: MetadataCondition | dict[str, Any] | None = Field(
        default=None,
        description="元数据过滤条件",
    )
    search_mode: SearchModeUnion | None = Field(
        default=None,
        description="检索模式配置",
    )

    def get_search_mode_dict(self) -> dict[str, Any] | None:
        """将搜索模式转换为底层函数所需的字典格式"""
        if self.search_mode is None:
            return None
        mode_data = self.search_mode.model_dump()
        mode_type = mode_data.pop("type")
        return {mode_type: mode_data}

    def get_metadata_condition_dict(self) -> dict[str, Any] | None:
        """获取元数据条件的字典格式"""
        if self.metadata_condition is None:
            return None
        if isinstance(self.metadata_condition, MetadataCondition):
            return self.metadata_condition.model_dump()
        return self.metadata_condition


class RetrievalRecord(BaseModel):
    """单条检索结果"""

    content: str = Field(..., description="检索内容")
    score: float = Field(..., description="相似度分数")
    title: str = Field(..., description="文档标题")
    metadata: dict[str, Any] = Field(default_factory=dict, description="元数据")


class RetrievalResponse(BaseModel):
    """检索响应模型"""

    records: list[RetrievalRecord] = Field(default_factory=list, description="检索结果列表")


# ============================================================================
# API 端点
# ============================================================================


def _dify_id(value: object) -> str:
    if isinstance(value, (list, tuple)) and len(value) == 1:
        value = value[0]
    return value if isinstance(value, str) else ""


def _scoped_chunks(chunks: list[dict[str, Any]], kb_id: str, selected: set[str] | None) -> list[dict[str, Any]]:
    """Parents may replace a child but cannot introduce another source document."""
    result = []
    for chunk in chunks:
        doc_id = _dify_id(chunk.get("doc_id"))
        if doc_id and _dify_id(chunk.get("kb_id")) == kb_id and (selected is None or doc_id in selected):
            result.append({**chunk, "kb_id": kb_id, "doc_id": doc_id})
    return result


async def _run_retrieval(
    request_data: RetrievalRequest,
    db: Session,
    tenant_id: str,
) -> RetrievalResponse | Response:
    """Execute the Dify-compatible retrieval contract."""
    # 提取请求参数
    question = request_data.query
    kb_id = request_data.knowledge_id
    use_kg = request_data.use_kg
    similarity_threshold = request_data.retrieval_setting.score_threshold
    top_k = request_data.retrieval_setting.top_k
    metadata_condition = request_data.get_metadata_condition_dict()
    search_mode_dict = request_data.get_search_mode_dict()

    doc_ids: list[str] = []

    try:
        # 验证知识库存在
        kb = KnowledgebaseService.get_by_id(db, kb_id)
        if not kb:
            return build_error_result(
                error_msg="知识库未找到",
                retcode=RetCode.NOT_FOUND,
            )

        if not KnowledgebaseService.accessible(db, kb_id, tenant_id):
            logger.warning("Dify retrieval access denied: tenant_id=%s knowledge_id=%s", tenant_id, kb_id)
            return JSONResponse(status_code=403, content={"error_code": int(RetCode.AUTHENTICATION_ERROR), "error_msg": "No authorization for this knowledge base."})

        # Resolve an active filter before any model, chunk or graph work.
        # An empty match set is final; a sentinel ID can still trigger KG IO.
        if metadata_condition:
            metas = DocMetadataService.get_flatted_meta_by_kbs(db, [kb_id])
            doc_ids = meta_filter(metas, convert_conditions(metadata_condition), metadata_condition.get("logic", "and"))
            if not doc_ids:
                return RetrievalResponse()

        # 初始化嵌入模型
        if kb.tenant_embd_id:
            embd_config = get_model_config_by_id(db, kb.tenant_embd_id, tenant_id=kb.tenant_id, model_type="embedding")
        else:
            embd_config = get_model_config_by_type_and_name(db, kb.tenant_id, LLMType.EMBEDDING.value, kb.embd_id)
        embd_mdl = LLMBundle(db, kb.tenant_id, embd_config)

        # 执行检索
        ranks = await settings.retriever.retrieval(
            question=question,
            filter_exp=None,
            embd_mdl=embd_mdl,
            tenant_id=kb.tenant_id,
            kb_names=[kb.name],
            kb_ids=[kb_id],
            page=1,
            page_size=top_k,
            similarity_threshold=similarity_threshold,
            vector_similarity_weight=0.3,
            top=top_k,
            doc_ids=doc_ids or None,
            rank_feature=label_question(db, question, [kb]),
            search_mode=search_mode_dict,
        )
        hits = _scoped_chunks(ranks["chunks"], kb_id, set(doc_ids) if metadata_condition else None)
        source_ids = {hit["doc_id"] for hit in hits}
        parents = settings.retriever.retrieval_by_children(hits, [kb.tenant_id]) if hits else []
        chunks = _scoped_chunks(parents, kb_id, source_ids)

        # The index can lag a move or deletion, even during parent lookup.
        ids = list(dict.fromkeys(chunk["doc_id"] for chunk in chunks))
        documents = DocumentService.get_by_ids(db, ids, cols=["id", "kb_id", "status"]) if ids else []
        live = {doc.id for doc in documents if doc.kb_id == kb_id and doc.status == "1"}
        matched = [doc_id for doc_id in ids if doc_id in live]
        metadata_map = DocMetadataService.get_metadata_for_documents(db, matched, kb_id) if matched else {}

        records: list[RetrievalRecord] = []
        # 知识图谱增强检索
        if use_kg:
            kg_chat_config = get_tenant_default_model_by_type(db, kb.tenant_id, LLMType.CHAT)
            kg_result = await settings.kg_retriever.retrieval(
                question,
                [kb.tenant_id],
                [kb_id],
                embd_mdl,
                LLMBundle(db, kb.tenant_id, kg_chat_config),
            )
            if kg_result.get("content_with_weight") and _dify_id(kg_result.get("kb_id", kb_id)) == kb_id:
                records.append(
                    RetrievalRecord(
                        content=kg_result["content_with_weight"],
                        score=kg_result.get("similarity", 1.0),
                        title=kg_result.get("docnm_kwd", ""),
                        metadata={"doc_id": "", "document_id": ""},
                    )
                )

        for chunk in chunks:
            doc_id = chunk["doc_id"]
            if doc_id not in live:
                continue
            meta = dict(metadata_map.get(doc_id, {}))
            meta["doc_id"] = doc_id
            # Dify expects metadata.document_id for external retrieval sources.
            meta["document_id"] = doc_id
            records.append(
                RetrievalRecord(
                    content=chunk.get("content_with_weight", ""),
                    score=chunk.get("similarity", 0.0),
                    title=chunk.get("docnm_kwd", ""),
                    metadata=meta,
                )
            )

        return RetrievalResponse(records=records)

    except Exception as e:
        error_msg = str(e)
        if "not_found" in error_msg.lower():
            return build_error_result(
                error_msg="未找到文档块，请检查文档块状态",
                retcode=RetCode.NOT_FOUND,
            )
        logger.exception("Dify retrieval failed")
        return build_error_result(
            error_msg=error_msg,
            retcode=RetCode.SERVER_ERROR,
        )


@router.post(
    "/dify/retrieval",
    summary="Dify 检索接口",
    response_model=RetrievalResponse,
    responses={
        200: {"description": "检索成功"},
        400: {"description": "Dify error_code=101: required arguments are missing / invalid or malformed arguments"},
        403: {"description": "Credentials or dataset access denied"},
        404: {"description": "知识库或文档块未找到"},
        500: {"description": "服务器内部错误"},
    },
)
async def retrieval(
    request_data: RetrievalRequest,
    db: Session = Depends(get_db),
    principal: Principal = Depends(current_user),
) -> RetrievalResponse | Response:
    """
    Dify 兼容的检索接口

    支持多种检索模式：
    - sparse: 稀疏检索（关键词匹配）
    - dense: 密集检索（向量相似度）
    - hybrid: 混合检索（加权融合）
    - fusion: 融合检索（RRF 排序）
    """
    return await _run_retrieval(request_data, db, principal.tenant_id)


@router.get(
    "/dify/retrieval/health",
    summary="Dify 连通性检查",
)
async def retrieval_health_check() -> JSONResponse:
    """Check connectivity without authentication or retrieval; use POST to search.

    Query parameters are ignored. This endpoint does not check storage or model
    readiness and never resolves database, API-key or retrieval dependencies.
    """
    return get_json_result(data=True)
