import json
import logging
import math
import re
from collections import OrderedDict, defaultdict
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, SupportsFloat

import numpy as np

from api.db.db_models import async_db_connection, db_connection
from common import settings
from common.constants import DEFAULT_FUSION_WEIGHTS, PAGERANK_FLD, TAG_FLD
from common.doc_store.doc_store_base import (
    EXACT_SCORE_NO_VECTOR,
    DocStoreConnection,
    FusionExpr,
    MatchDenseExpr,
    OrderByExpr,
)
from common.float_utils import get_float
from common.misc_utils import thread_pool_exec
from common.string_utils import remove_redundant_spaces
from common.tag_feature_utils import parse_tag_features
from core.nlp import is_english, query, rag_tokenizer


def index_name(uid: str | list[str], kb_names: str | list[str] | None = None) -> list[str]:
    if settings.DOC_ENGINE_SERENEDB:
        # All datasets of one tenant share a physical table. Keep the
        # distinct KB IDs in the bound query even when a table is repeated.
        tenants = [uid] if isinstance(uid, str) else uid
        if any(not isinstance(tenant, str) or not tenant.strip() for tenant in tenants):
            raise ValueError("A tenant id is required")
        return list(dict.fromkeys(f"multirag_{tenant}" for tenant in tenants))
    if kb_names is None:
        kb_names = []
    elif isinstance(kb_names, str):
        kb_names = [kb_names]

    # 无知识库名时兼容旧调用，避免返回 None
    if not kb_names:
        if isinstance(uid, str):
            return [f"multirag_{uid}"]
        if isinstance(uid, list):
            return [f"multirag_{u}" for u in uid if isinstance(u, str) and u]
        return []

    # 情况1：单个 UID + 多个 KB
    if isinstance(uid, str):
        return [f"multirag_{uid}_{kb}" for kb in kb_names]

    # 情况2：UID 列表
    if isinstance(uid, list):
        uid = [u for u in uid if isinstance(u, str) and u]
        if not uid:
            return []

        # 完全一一对应
        if len(uid) == len(kb_names):
            return [f"multirag_{u}_{kb}" for u, kb in zip(uid, kb_names)]

        # 单租户 + 多 KB
        if len(uid) == 1:
            return [f"multirag_{uid[0]}_{kb}" for kb in kb_names]

        # 多租户 + 单 KB
        if len(kb_names) == 1:
            return [f"multirag_{u}_{kb_names[0]}" for u in uid]

        raise ValueError("Dataset/tenant binding is ambiguous; preserve the tenant for each dataset")

    return []


def index_name_one(uid: str, kb_name: str) -> str:
    if settings.DOC_ENGINE_SERENEDB:
        return index_name(uid)[0]
    return f"multirag_{uid}_{kb_name}"


def management_options() -> dict[str, bool]:
    """For authenticated document administration only, never request data."""
    return {"include_unavailable": True} if settings.DOC_ENGINE_SERENEDB else {}


def _chunk_scalar(value: object) -> str:
    if isinstance(value, (list, tuple)):
        value = value[0] if len(value) == 1 else None
    return value if isinstance(value, str) else ""


def _is_dataset_raptor_chunk(chunk: dict[str, object]) -> bool:
    return _chunk_scalar(chunk.get("doc_id")) == "graph_raptor_x" and _chunk_scalar(chunk.get("raptor_kwd")) == "raptor" and bool(_chunk_scalar(chunk.get("kb_id")))


def _mode_weights(search_mode: dict[str, Any] | None) -> tuple[str, float, float]:
    """Return normalized lexical/vector weights for the selected candidate mode."""
    if not search_mode:
        return "dense", 0.0, 1.0
    if len(search_mode) != 1:
        raise ValueError("Select exactly one search mode")
    mode, params = next(iter(search_mode.items()))
    if mode == "dense":
        return mode, 0.0, 1.0
    if mode == "sparse":
        return mode, 1.0, 0.0
    if mode == "hybrid":
        sparse, dense = float(params.get("weight_sparse", 0.3)), float(params.get("weight_dense", 0.7))
    elif mode == "fusion":
        parts = params.get("weights", DEFAULT_FUSION_WEIGHTS).split(",")
        if len(parts) != 2:
            raise ValueError("Fusion weights must contain lexical and vector values")
        sparse, dense = (float(part) for part in parts)
    else:
        raise ValueError(f"Unsupported search mode: {mode}")
    total = sparse + dense
    if not all(math.isfinite(weight) and weight >= 0 for weight in (sparse, dense)) or not math.isfinite(total) or total <= 0:
        raise ValueError("Search weights must be finite, nonnegative and have a positive sum")
    return mode, sparse / total, dense / total


def _component_score(scores: Sequence[SupportsFloat | None] | np.ndarray | None, index: int) -> float | None:
    """Return one chunk's lexical or vector score, or None when no path computed it.

    Clients show None as unavailable and 0.0 as a real zero match, so a ranking
    path never fills a component it did not compute.
    """
    if scores is None or scores[index] is None:
        return None
    value = float(scores[index])
    return value if math.isfinite(value) else None


def _mean_component(chunks: list[dict[str, Any]], key: str) -> float | None:
    """Average a component over merged child chunks; unavailable if any child lacks it."""
    values = [chunk.get(key) for chunk in chunks]
    if not values or any(value is None for value in values):
        return None
    mean = float(np.mean([float(value) for value in values]))
    return mean if math.isfinite(mean) else None


class Dealer:
    def __init__(self, dataStore: DocStoreConnection):
        self.qryr = query.FulltextQueryer()
        self.dataStore = dataStore

        # 基础搜索字段（ES/OpenSearch/Infinity 兼容）
        base_fields = ["title_tks^10", "title_sm_tks^5", "important_kwd^30", "important_tks^20", "question_tks^20", "content_ltks^2", "content_sm_ltks"]

        # Milvus 额外支持 content_with_weight 搜索（ES 中该字段不可索引）
        if dataStore.db_type() == "milvus":
            base_fields.append("content_with_weight")

        self.qryr.flds = base_fields

    @dataclass
    class SearchResult:
        total: int
        ids: list[str]
        query_vector: list[float] = None
        field: dict | None = None
        highlight: dict | None = None
        aggregation: list | dict | None = None
        keywords: list[str] | None = None
        group_docs: list[list] | None = None

    @dataclass
    class QueryResult:
        total: int
        ids: list[str]
        field: dict | None = None
        aggregation: list | dict | None = None
        keywords: list[str] | None = None
        group_docs: list[list] | None = None

    # def get_vector(self, collection_name, txt, emb_mdl, topk=10, similarity=0.1):
    async def get_vector(self, txt, emb_mdl, topk=10, similarity=0.1):
        qv, _ = await thread_pool_exec(emb_mdl.encode_queries, txt)
        shape = np.array(qv).shape
        if len(shape) > 1:
            raise Exception(f"Dealer.get_vector returned array's shape {shape} doesn't match expectation(exact one dimension).")

        embedding_data = [get_float(v) for v in qv]
        vector_dim = len(embedding_data)

        # # 修改点：先使用标准向量字段名，避免报错
        # vector_column_name = "vector"
        #
        # # 再检查维度特定字段是否存在于集合中，如果存在则使用它
        # try:
        #     schema = self.dataStore.describe_collection(collection_name)
        #     for field in schema['fields']:
        #         if field['name'] == f"q_{vector_dim}_vec":
        #             vector_column_name = f"q_{vector_dim}_vec"
        #             break
        # except Exception as e:
        #     logging.warning(f"检查字段 q_{vector_dim}_vec 时出错: {str(e)}，将使用默认字段 vector")

        vector_column_name = f"q_{vector_dim}_vec"

        logging.info(f"使用向量字段: {vector_column_name} 进行查询，维度: {vector_dim}")
        return MatchDenseExpr(vector_column_name, embedding_data, "float", "cosine", topk, {"similarity": similarity})

    async def _existing_doc_ids(self, doc_ids: list[str]) -> set[str]:
        if not doc_ids:
            return set()
        from api.db.services.document_service import DocumentService

        # Recheck SQL on each retrieval; a cached positive result could keep
        # serving a document after its row has been deleted.
        async with async_db_connection() as db:
            return await DocumentService.get_existing_ids_async(db, doc_ids)

    async def _prune_deleted_chunks(self, sres: SearchResult, kb_ids: list[str] | None = None, *, source_scope: tuple[str, str, str] | None = None) -> SearchResult:
        # Fallback for residual index chunks after their document SQL row is
        # removed. Physical cleanup still belongs to the document delete path;
        # retrieval only filters candidates with no verifiable parent. Dataset
        # RAPTOR summaries have a reserved virtual document ID; they require
        # their marker and a live selected SQL dataset instead of a Document row.
        # Preserve the backend total; public counts are rebuilt after filtering.
        fields = sres.field or {}
        doc_ids = [_chunk_scalar(chunk.get("doc_id")) for chunk_id in sres.ids if (chunk := fields.get(chunk_id)) and not _is_dataset_raptor_chunk(chunk) and _chunk_scalar(chunk.get("doc_id"))]
        summary_kb_ids = [_chunk_scalar(chunk.get("kb_id")) for chunk_id in sres.ids if (chunk := fields.get(chunk_id)) and _is_dataset_raptor_chunk(chunk)]
        if source_scope is not None:
            from api.db.services.document_service import DocumentService

            # Only verify this search window, before any passage can reach
            # a reranker. A map lookup must never return dataset summaries.
            async with async_db_connection() as db:
                existing = await DocumentService.get_live_source_ids_async(db, *source_scope, doc_ids)
            existing_kbs: set[str] = set()
        else:
            existing = await self._existing_doc_ids(doc_ids)
            existing_kbs = await self._existing_kb_ids(summary_kb_ids)
        if kb_ids is not None:
            existing_kbs.intersection_update(kb_ids)
        ids = [
            chunk_id
            for chunk_id in sres.ids
            if (chunk := fields.get(chunk_id)) and (_chunk_scalar(chunk.get("kb_id")) in existing_kbs if _is_dataset_raptor_chunk(chunk) else _chunk_scalar(chunk.get("doc_id")) in existing)
        ]
        if len(ids) == len(sres.ids):
            return sres
        logging.warning("Pruned %s chunks without a live SQL parent.", len(sres.ids) - len(ids))
        return self.SearchResult(
            total=sres.total,
            ids=ids,
            query_vector=sres.query_vector,
            field={chunk_id: fields[chunk_id] for chunk_id in ids},
            highlight={chunk_id: sres.highlight[chunk_id] for chunk_id in ids if chunk_id in sres.highlight} if sres.highlight else sres.highlight,
            aggregation=sres.aggregation,
            keywords=sres.keywords,
            group_docs=sres.group_docs,
        )

    async def _existing_kb_ids(self, kb_ids: list[str]) -> set[str]:
        if not kb_ids:
            return set()
        from api.db.services.knowledgebase_service import KnowledgebaseService

        async with async_db_connection() as db:
            return await KnowledgebaseService.get_existing_ids_async(db, kb_ids)

    def get_filters(self, req: dict[str, Any]) -> dict[str, Any]:
        condition: dict[str, Any] = {}
        for key, field in {"kb_ids": "kb_id", "doc_ids": "doc_id"}.items():
            if key in req and req[key] is not None:
                condition[field] = req[key]
        # TODO(yzc): `available_int` is nullable however infinity doesn't support nullable columns.
        for key in ["id", "knowledge_graph_kwd", "available_int", "entity_kwd", "from_entity_kwd", "to_entity_kwd", "removed_kwd"]:
            if key in req and req[key] is not None:
                condition[key] = req[key]
        if isinstance(req.get("must_not"), dict):
            condition["must_not"] = req["must_not"]
        if req.get("filter_exp"):
            exp = req["filter_exp"]
            # 如果 filter_exp 中含有 LIKE，就作为 content_with_weight 过滤，
            # 否则走 auth 逻辑
            if "like" in exp.lower():
                condition["content_with_weight"] = exp
            else:
                condition["auth"] = exp
        return condition

    async def search(
        self,
        req: dict[str, Any],
        idx_names: str | list[str],
        kb_ids: list[str],
        emb_mdl: Any = None,
        highlight: bool | list | None = False,
        rank_feature: dict | None = None,
        *,
        include_unavailable: bool = False,
    ) -> SearchResult:
        visibility: dict[str, Any] = {}
        if "dataset_indices" in req and self.dataStore.db_type() == "serenedb":
            visibility["dataset_indices"] = req["dataset_indices"]
        if include_unavailable:
            if self.dataStore.db_type() != "serenedb" or len(kb_ids) != 1 or len(req.get("doc_ids") or []) != 1:
                raise ValueError("Management search requires one authorized document")
            visibility["include_unavailable"] = True
        if req.get("doc_ids") == [] or req.get("id") == []:
            return self.SearchResult(total=0, ids=[], query_vector=[], field={}, highlight={}, aggregation=[], keywords=[])
        if highlight is None:
            highlight = False

        """Retrieve candidates through the selected engine's shared contract."""
        # ---------- 通用预处理 ----------
        filters = self.get_filters(req)
        pg = int(req.get("page", 1)) - 1
        topk = int(req.get("topk", 1024))
        size = int(req.get("size", topk))
        offset = pg * size
        limit = size

        default_fields = [
            "docnm_kwd",
            "content_ltks",
            "kb_id",
            "img_id",
            "doc_type_kwd",
            "title_tks",
            "important_kwd",
            "tag_kwd",
            "position_int",
            "doc_id",
            "chunk_order_int",
            "page_num_int",
            "top_int",
            "create_timestamp_flt",
            "knowledge_graph_kwd",
            "question_kwd",
            "question_tks",
            "available_int",
            "content_with_weight",
            "mom_id",
            "raptor_kwd",
            PAGERANK_FLD,
            TAG_FLD,
        ]
        src: list[str] = list(req.get("fields", default_fields))
        if req.get("source_read"):
            src.extend(("removed_kwd", "toc_kwd"))
            if self.dataStore.db_type() in ("milvus", "elasticsearch", "opensearch", "serenedb"):
                src.append("compile_kwd")
        if self.dataStore.db_type() == "infinity":
            if "row_id()" not in src:
                src.append("row_id()")
        else:
            src = [field for field in src if field != "row_id()"]
        highlight_fields = ["content_ltks", "title_tks"]
        if not highlight:
            highlight_fields = []
        elif isinstance(highlight, list):
            highlight_fields = highlight

        qst: str = req.get("question", "")
        q_vec: list[float] = []
        kwds: set[str] = set()

        # 内部工具: 关键词扩展 & SearchResult 构造
        def _process_keywords(raw_kw: list[str]) -> list[str]:
            for k in raw_kw:
                kwds.add(k)
                for tok in rag_tokenizer.fine_grained_tokenize(k).split():
                    if len(tok) >= 2:
                        kwds.add(tok)
            return list(kwds)

        def _build_result(results: Any, kwds: list[str]) -> Dealer.SearchResult:
            total = self.dataStore.get_total(results)
            keywords = _process_keywords(kwds)
            ids = self.dataStore.get_doc_ids(results)
            highlight_rst = self.dataStore.get_highlight(results, keywords, "content_with_weight")
            aggs = self.dataStore.get_aggregation(results, "docnm_kwd")
            fields = self.dataStore.get_fields(results, src + ["_score"])
            return self.SearchResult(
                total=total,
                ids=ids,
                query_vector=q_vec,
                aggregation=aggs,
                highlight=highlight_rst,
                field=fields,
                keywords=keywords,
            )

        if qst and self.dataStore.db_type() == "infinity" and (len(kb_ids) > 1 or (isinstance(idx_names, list) and len(idx_names) > 1)):
            # Infinity table identity is index + dataset ID. Query bound pairs,
            # never the two independent lists' cross product. Merge before paging.
            indices = [idx_names] if isinstance(idx_names, str) else idx_names
            pairs = req.get("dataset_indices")
            if pairs is None:
                if len(indices) == 1:
                    pairs = [(indices[0], kb_id) for kb_id in kb_ids]
                elif len(indices) == len(kb_ids):
                    pairs = list(zip(indices, kb_ids))
                else:
                    raise ValueError("Dataset/index binding is ambiguous")
            pool_size = min(topk, offset + limit)
            cached_dense = None
            configured = req.get("search_mode") or ({"sparse": {}} if emb_mdl is None else None)
            _, _, dense_weight = _mode_weights(configured)
            if dense_weight > 0:
                if emb_mdl is None:
                    raise ValueError("Vector search requires an embedding model")
                cached_dense = await self.get_vector(qst, emb_mdl, topk, req.get("similarity", 0.1))
            fields = {}
            highlights = {}
            keywords = set()
            counts: dict[str, int] = defaultdict(int)
            total = 0
            for index, kb_id in pairs:
                bound_req = {**req, "kb_ids": [kb_id], "page": 1, "size": pool_size, "_dense_query": cached_dense}
                bound_req.pop("dataset_indices", None)
                part = await self.search(bound_req, [index], [kb_id], emb_mdl, highlight, rank_feature)
                total += part.total
                for chunk_id in part.ids:
                    row = part.field[chunk_id]
                    if chunk_id in fields and (fields[chunk_id].get("doc_id"), fields[chunk_id].get("kb_id")) != (row.get("doc_id"), row.get("kb_id")):
                        raise ValueError("Conflicting chunk dataset identity")
                    fields[chunk_id] = row
                highlights.update(part.highlight or {})
                keywords.update(part.keywords or [])
                for name, count in part.aggregation or []:
                    counts[name] += count
            ids = sorted(fields, key=lambda chunk_id: (-get_float(fields[chunk_id].get("_score", 0)), chunk_id))[offset : offset + limit]
            return self.SearchResult(
                total=total,
                ids=ids,
                query_vector=cached_dense.embedding_data if cached_dense is not None else [],
                field={chunk_id: fields[chunk_id] for chunk_id in ids},
                highlight={chunk_id: highlights[chunk_id] for chunk_id in ids if chunk_id in highlights},
                aggregation=list(counts.items()),
                keywords=sorted(keywords),
            )

        # ---------- 无 query: 浏览/排序 ----------
        if not qst:
            order_by = OrderByExpr()
            if req.get("sort"):
                order_by.asc("chunk_order_int").asc("page_num_int").asc("top_int").desc("create_timestamp_flt")
            res = await thread_pool_exec(self.dataStore.search, src, [], filters, [], order_by, offset, limit, idx_names, kb_ids, **visibility)
            keywords_raw: list[str] = []
            return _build_result(res, keywords_raw)

        # Build backend-neutral expressions so all modes share filters,
        # candidate ranking and global pagination instead of Milvus-only APIs.
        configured_mode = req.get("search_mode")
        if not configured_mode and emb_mdl is None:
            configured_mode = {"sparse": {}}
        mode, weight_sparse, weight_dense = _mode_weights(configured_mode)
        # Candidate fusion weights are independent of the requested final
        # vector similarity weight. Only relax lexical recall in hybrid mode.
        hybrid = weight_sparse > 0 and weight_dense > 0
        relaxed = hybrid and req.get("vector_similarity_weight", 0.3) >= 0.8
        initial_min, retry_min = (0.0, 0.0) if relaxed else (0.3, 0.1)
        match_text, keywords_raw = self.qryr.question(qst, min_match=initial_min)
        if match_text is not None:
            match_text.topn = topk
            if hybrid:
                # English expressions normally omit the optional clause.
                match_text.extra_options["minimum_should_match"] = initial_min
        elif weight_sparse > 0:
            raise ValueError("Search question does not produce lexical terms")
        match_dense = None
        if weight_dense > 0:
            if emb_mdl is None:
                raise ValueError(f"{mode} search requires an embedding model")
            match_dense = deepcopy(req["_dense_query"]) if req.get("_dense_query") is not None else await self.get_vector(qst, emb_mdl, topk, req.get("similarity", 0.1))
            q_vec = match_dense.embedding_data
            if self.dataStore.db_type() not in {"infinity", "elasticsearch", "opensearch"}:
                src.append(match_dense.vector_column_name)
        match_exprs = []
        if weight_sparse > 0:
            match_exprs.append(match_text)
        if match_dense is not None:
            match_exprs.append(match_dense)
        if weight_sparse > 0 and weight_dense > 0:
            match_exprs.append(FusionExpr("weighted_sum", topk, {"weights": f"{weight_sparse:g},{weight_dense:g}"}))
        order_by = OrderByExpr()
        logging.info("Executing %s retrieval", mode)
        res = await thread_pool_exec(
            self.dataStore.search, src, highlight_fields, filters.copy(), deepcopy(match_exprs), order_by, offset, limit, idx_names, kb_ids, rank_feature=rank_feature, **visibility
        )
        # Relax relevance only; document, availability and permission predicates
        # remain identical. Copy expressions because adapters may rewrite them.
        if match_dense is not None and self.dataStore.get_total(res) == 0:
            if weight_sparse > 0:
                match_text_low, _ = self.qryr.question(qst, min_match=retry_min)
                match_text_low.extra_options["minimum_should_match"] = retry_min
                match_text_low.topn = topk
                match_exprs[0] = match_text_low
            match_dense.extra_options["similarity"] = min(float(req.get("similarity", 0.1)), 0.17)
            res = await thread_pool_exec(
                self.dataStore.search, src, highlight_fields, filters.copy(), deepcopy(match_exprs), order_by, offset, limit, idx_names, kb_ids, rank_feature=rank_feature, **visibility
            )
        return _build_result(res, keywords_raw)

    def get_aggregation(self, res, g):
        if "aggregations" not in res or "aggs_" + g not in res["aggregations"]:
            return
        bkts = res["aggregations"]["aggs_" + g]["buckets"]
        return [(b["key"], b["doc_count"]) for b in bkts]

    def get_highlight(self, res, keywords, fieldnm):
        ans = {}
        for d in res[0]:
            # 从字典中提取 'entity' 部分
            entity = d.get("entity", {})
            # 'highlight' 字段可能不存在，因此需要通过 get 方法来访问
            hlts = entity.get("highlight")
            if not hlts:
                continue
            txt = "...".join(list(next(iter(hlts.items()))[1]))

            # 判断文本是否为英文
            if not is_english(txt.split()):
                ans[entity.get("doc_id", "")] = txt
                continue

            # 如果不是英文文本，则获取字段对应的文本
            txt = d["_source"][fieldnm]
            txt = re.sub(r"[\r\n]", " ", txt, flags=re.IGNORECASE | re.MULTILINE)
            txts = []

            # 分割文本并为关键词加上高亮标记
            for t in re.split(r"[.?!;\n]", txt):
                for w in keywords:
                    t = re.sub(r"(^|[ .?/'\"\(\)!,:;-])(%s)([ .?/'\"\(\)!,:;-])" % re.escape(w), r"\1<em>\2</em>\3", t, flags=re.IGNORECASE | re.MULTILINE)
                if not re.search(r"<em>[^<>]+</em>", t, flags=re.IGNORECASE | re.MULTILINE):
                    continue
                txts.append(t)

            # 拼接并返回最终结果
            ans[entity.get("doc_id", "")] = "...".join(txts) if txts else txt

        return ans

    @staticmethod
    def trans2floats(txt):
        return [get_float(t) for t in txt.split("\t")]

    def insert_citations(self, answer, chunks, chunk_v, embd_mdl, tkweight=0.1, vtweight=0.9):
        assert len(chunks) == len(chunk_v)
        if not chunks:
            return answer, set()
        pieces = re.split(r"(```)", answer)
        if len(pieces) >= 3:
            i = 0
            pieces_ = []
            while i < len(pieces):
                if pieces[i] == "```":
                    st = i
                    i += 1
                    while i < len(pieces) and pieces[i] != "```":
                        i += 1
                    if i < len(pieces):
                        i += 1
                    pieces_.append("".join(pieces[st:i]) + "\n")
                else:
                    # Sentence boundary regex includes Arabic punctuation (، ؛ ؟ ۔)
                    pieces_.extend(re.split(r"([^\|][；。？!！،؛؟۔\n]|[a-z\u0600-\u06FF][.?;!،؛؟][ \n])", pieces[i]))
                    i += 1
            pieces = pieces_
        else:
            # Sentence boundary regex includes Arabic punctuation (، ؛ ؟ ۔)
            pieces = re.split(r"([^\|][；。？!！،؛؟۔\n]|[a-z\u0600-\u06FF][.?;!،؛؟][ \n])", answer)
        for i in range(1, len(pieces)):
            if re.match(r"([^\|][；。？!！،؛؟۔\n]|[a-z\u0600-\u06FF][.?;!،؛؟][ \n])", pieces[i]):
                pieces[i - 1] += pieces[i][0]
                pieces[i] = pieces[i][1:]
        idx = []
        pieces_ = []
        for i, t in enumerate(pieces):
            if len(t) < 5:
                continue
            idx.append(i)
            pieces_.append(t)
        logging.info(f"{answer} => {pieces_}")
        if not pieces_:
            return answer, set()

        ans_v, _ = embd_mdl.encode(pieces_)
        for i in range(len(chunk_v)):
            if len(ans_v[0]) != len(chunk_v[i]):
                chunk_v[i] = [0.0] * len(ans_v[0])
                logging.warning(f"The dimension of query and chunk do not match: {len(ans_v[0])} vs. {len(chunk_v[i])}")

        assert len(ans_v[0]) == len(chunk_v[0]), f"The dimension of query and chunk do not match: {len(ans_v[0])} vs. {len(chunk_v[0])}"

        chunks_tks = [rag_tokenizer.tokenize(self.qryr.rmWWW(ck)).split() for ck in chunks]
        cites = {}
        thr = 0.63
        while thr > 0.3 and len(cites.keys()) == 0 and pieces_ and chunks_tks:
            for i, a in enumerate(pieces_):
                sim, tksim, vtsim = self.qryr.hybrid_similarity(ans_v[i], chunk_v, rag_tokenizer.tokenize(self.qryr.rmWWW(pieces_[i])).split(), chunks_tks, tkweight, vtweight)
                mx = np.max(sim) * 0.99
                logging.info(f"{pieces_[i]} SIM: {mx}")
                if mx < thr:
                    continue
                cites[idx[i]] = list({str(ii) for ii in range(len(chunk_v)) if sim[ii] > mx})[:4]
            thr *= 0.8

        res = ""
        seted = set()
        for i, p in enumerate(pieces):
            res += p
            if i not in idx:
                continue
            if i not in cites:
                continue
            for c in cites[i]:
                assert int(c) < len(chunk_v)
            for c in cites[i]:
                if c in seted:
                    continue
                res += f" [ID:{c}]"
                seted.add(c)

        return res, seted

    def _rank_feature_scores(self, query_rfea, search_res):
        ## For rank feature(tag_fea) scores.
        rank_fea = []
        pageranks = []
        for chunk_id in search_res.ids:
            pageranks.append(search_res.field[chunk_id].get(PAGERANK_FLD, 0))
        pageranks = np.nan_to_num(np.array(pageranks, dtype=float), nan=0.0, posinf=0.0, neginf=0.0)

        if not query_rfea:
            return pageranks

        query_tag_features = {t: s for t, s in query_rfea.items() if t != PAGERANK_FLD}
        q_denor = np.sqrt(np.sum([s * s for s in query_tag_features.values()]))
        if q_denor <= 0:
            return pageranks
        for i in search_res.ids:
            nor, denor = 0, 0
            if not search_res.field[i].get(TAG_FLD):
                rank_fea.append(0)
                continue
            tag_features = parse_tag_features(search_res.field[i].get(TAG_FLD), allow_json_string=True, allow_python_literal=True)
            if not tag_features:
                rank_fea.append(0)
                continue
            for t, sc in tag_features.items():
                if t in query_tag_features:
                    nor += query_tag_features[t] * sc
                denor += sc * sc
            if denor == 0:
                rank_fea.append(0)
            else:
                rank_fea.append(nor / np.sqrt(denor) / q_denor)
        return np.nan_to_num(np.array(rank_fea) * 10.0 + pageranks, nan=0.0, posinf=0.0, neginf=0.0)

    @staticmethod
    def _rerank_tokens(sres: Any, cfield: str) -> list[list[str]]:
        # 处理文本相似度比较所需的token列表
        ins_tw = []
        for i in sres.ids:
            content_ltks = list(OrderedDict.fromkeys(sres.field[i][cfield].split()))
            # 处理 title_tks 字段
            title_tks = []
            if "title_tks" in sres.field[i]:
                if isinstance(sres.field[i]["title_tks"], str):
                    title_tks = [t for t in sres.field[i]["title_tks"].split() if t]
                elif isinstance(sres.field[i]["title_tks"], list):
                    title_tks = [t for t in sres.field[i]["title_tks"] if t]

            # 处理 question_tks 字段
            question_tks = []
            if "question_tks" in sres.field[i]:
                if isinstance(sres.field[i]["question_tks"], str):
                    question_tks = [t for t in sres.field[i]["question_tks"].split() if t]
                elif isinstance(sres.field[i]["question_tks"], list):
                    question_tks = [t for t in sres.field[i]["question_tks"] if t]

            important_kwd = []
            # 处理important_kwd字段，它可能是字符串或列表
            if "important_kwd" in sres.field[i]:
                if isinstance(sres.field[i]["important_kwd"], list):
                    important_kwd = sres.field[i]["important_kwd"]
                elif isinstance(sres.field[i]["important_kwd"], str):
                    if sres.field[i]["important_kwd"]:
                        important_kwd = [sres.field[i]["important_kwd"]]

            # 合并所有token，给不同来源的token加权
            tks = content_ltks + title_tks * 2 + important_kwd * 5 + question_tks * 6
            ins_tw.append(tks)

        return ins_tw

    async def _knn_scores(self, sres: SearchResult, idx_names: list[str], kb_ids: list[str], filters: dict[str, Any]) -> dict[str, float | None]:
        """Recover exact cosine scores, retaining candidate and dataset bindings.

        A bounded server-side exact pass avoids ANN omissions and the different
        native ES/OpenSearch score transforms. Both scripts return cosine + 1,
        or EXACT_SCORE_NO_VECTOR for a candidate without a stored vector, which
        maps to None: it has no vector similarity to report.
        """
        if not sres.ids or not sres.query_vector or not kb_ids:
            return {}
        if len(idx_names) != len(kb_ids):
            raise ValueError("Each selected dataset must have one index binding")
        scores: dict[str, float | None] = {}
        for index, kb_id in zip(idx_names, kb_ids, strict=True):
            ids = [identifier for identifier in sres.ids if _chunk_scalar(sres.field[identifier].get("kb_id")) == kb_id]
            if not ids:
                continue
            dense = MatchDenseExpr(f"q_{len(sres.query_vector)}_vec", sres.query_vector, "float", "cosine", len(ids), {"exact": True})
            result = await thread_pool_exec(self.dataStore.search, [], [], {**filters, "id": ids}, [dense], OrderByExpr(), 0, len(ids), [index], [kb_id])
            raw_scores = self.dataStore.get_scores(result)
            if not set(raw_scores).issubset(ids):
                raise ValueError("Vector scoring returned an unauthorized candidate")
            for identifier, raw in raw_scores.items():
                if raw == EXACT_SCORE_NO_VECTOR:
                    scores[identifier] = None
                elif 0 <= raw <= 2.000001:
                    scores[identifier] = min(1.0, raw - 1.0)
                else:
                    raise ValueError("Vector scoring returned an invalid cosine score")
        return scores

    async def fetch_chunk_vectors(self, chunk_ids: list[str], tenant_ids: str | list[str], kb_ids: list[str], dim: int, *, kb_names: list[str], doc_ids: list[str]) -> dict[str, list[float]]:
        """Fetch citation vectors for one authorized dataset and its documents."""
        if not chunk_ids or not kb_ids or not doc_ids:
            return {}
        indexes = index_name(tenant_ids, kb_names)
        if len(kb_ids) != 1 or len(indexes) != 1 or dim <= 0:
            raise ValueError("Citation vectors require one explicit dataset binding and dimension")
        field = f"q_{dim}_vec"
        result = await thread_pool_exec(
            self.dataStore.search, [field, "doc_id"], [], {"id": list(dict.fromkeys(chunk_ids)), "doc_id": doc_ids, "available_int": 1}, [], OrderByExpr(), 0, len(chunk_ids), indexes, kb_ids
        )
        rows = self.dataStore.get_fields(result, [field, "doc_id"])
        if not set(rows).issubset(chunk_ids):
            raise ValueError("Citation hydration returned an unauthorized candidate")
        vectors: dict[str, list[float]] = {}
        for identifier, row in rows.items():
            if field not in row:
                # Lexical candidates may legitimately have no embedding. Keep
                # their historical zero-vector citation semantics.
                vectors[identifier] = [0.0] * dim
                continue
            vector = row[field]
            if isinstance(vector, str):
                vector = [float(value) for value in vector.split("\t")]
            if not isinstance(vector, list) or len(vector) != dim or any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) for value in vector):
                raise ValueError("Invalid citation vector")
            vectors[identifier] = vector
        return vectors

    def rerank_with_knn(
        self, sres: SearchResult, query: str, knn_scores: dict[str, float | None], tkweight: float = 0.3, vtweight: float = 0.7, cfield: str = "content_ltks", rank_feature: dict | None = None
    ) -> tuple[np.ndarray, np.ndarray, list[float | None]]:
        _, keywords = self.qryr.question(query)
        tksim = np.array(self.qryr.token_similarity(keywords, self._rerank_tokens(sres, cfield)), dtype=np.float64)
        vector_scores = [knn_scores[identifier] for identifier in sres.ids]
        # A chunk without a stored vector ranks as the historical zero vector
        # did, but has no vector similarity to report.
        vtsim = np.array([0.0 if score is None else score for score in vector_scores], dtype=np.float64)
        # Preserve FulltextQueryer's historical all-zero vector fallback.
        sim = tksim if np.sum(vtsim) == 0 else tkweight * tksim + vtweight * vtsim
        return sim + self._rank_feature_scores(rank_feature, sres), tksim, vector_scores

    def rerank(
        self, sres: SearchResult, query: str, tkweight: float = 0.3, vtweight: float = 0.7, cfield: str = "content_ltks", rank_feature: dict | None = None
    ) -> tuple[np.ndarray, list[float] | None, list[float | None] | None]:
        """
        对搜索结果进行重排序

        Args:
            sres: 搜索结果
            query: 查询文本
            tkweight: 词项相似度权重
            vtweight: 向量相似度权重
            cfield: 内容字段名

        Returns:
            重排序后的相似度分数，以及实际计算的词项、向量相似度；未计算的分量为 None
        """
        _, keywords = self.qryr.question(query)

        # 检查结果是否为空
        if not sres.ids:
            return np.array([], dtype=np.float64), [], []

        # 获取结果中的嵌入向量
        vector_dim = len(sres.query_vector) if sres.query_vector else 0
        logging.info(f"rerank: vector_dim={vector_dim}, sres.ids count={len(sres.ids)}")

        if vector_dim == 0:
            logging.warning("rerank: query_vector 为空，无法计算向量相似度")
            # 沿用引擎全文分数排序；它不是词项或向量相似度，两个分量均未计算
            sim = np.array([sres.field[id].get("_score", 0.0) for id in sres.ids], dtype=np.float64)
            return sim, None, None

        if vector_dim != 768:
            dim_field = f"q_{vector_dim}_vec"
        else:
            dim_field = "vector"

        ins_embd = []
        zero_count = 0
        # 缺少向量的分块用零向量参与排序，但不报告向量相似度
        missing_vectors: set[int] = set()
        for position, i in enumerate(sres.ids):
            # 优先使用维度特定字段，如果没有则使用标准vector字段
            if dim_field in sres.field[i] and sres.field[i][dim_field]:
                vector = sres.field[i][dim_field]
            elif sres.field[i].get(f"q_{vector_dim}_vec") is None:
                vector = [0.0] * vector_dim
                zero_count += 1
                missing_vectors.add(position)
            else:
                vector = sres.field[i].get(f"q_{vector_dim}_vec", [0.0] * vector_dim)

            # 确保向量是列表格式
            if isinstance(vector, str):
                # 如果是字符串格式，尝试解析
                try:
                    vector = [get_float(v) for v in vector.split("\t")]
                except Exception:
                    vector = [0.0] * vector_dim
                    zero_count += 1
                    missing_vectors.add(position)

            ins_embd.append(vector)

        logging.info(f"rerank: 获取到 {len(ins_embd)} 个向量，其中 {zero_count} 个为零向量，dim_field={dim_field}")

        ins_tw = self._rerank_tokens(sres, cfield)

        ## For rank feature(tag_fea) scores.
        rank_fea = self._rank_feature_scores(rank_feature, sres)

        # 计算混合相似度
        sim, tksim, vtsim = self.qryr.hybrid_similarity(sres.query_vector, ins_embd, keywords, ins_tw, tkweight, vtweight)
        vector_scores = [None if position in missing_vectors else float(score) for position, score in enumerate(vtsim)]

        return sim + rank_fea, [float(score) for score in tksim], vector_scores

    def rerank_by_model(self, rerank_mdl, sres, query, tkweight=0.3, vtweight=0.7, cfield="content_ltks", rank_feature: dict | None = None):
        _, keywords = self.qryr.question(query)

        for i in sres.ids:
            if isinstance(sres.field[i].get("important_kwd", []), str):
                sres.field[i]["important_kwd"] = [sres.field[i]["important_kwd"]]
        ins_tw = []
        for i in sres.ids:
            content_ltks = sres.field[i][cfield].split()
            title_tks = [t for t in sres.field[i].get("title_tks", "").split() if t]
            important_kwd = sres.field[i].get("important_kwd", [])
            # 将 RepeatedScalarContainer 转换为列表
            if not isinstance(important_kwd, list):
                important_kwd = list(important_kwd)
            tks = content_ltks + title_tks + important_kwd
            ins_tw.append(tks)

        tksim = self.qryr.token_similarity(keywords, ins_tw)
        vtsim, _ = rerank_mdl.similarity(query, [remove_redundant_spaces(" ".join(tks)) for tks in ins_tw])
        ## For rank feature(tag_fea) scores.
        rank_fea = self._rank_feature_scores(rank_feature, sres)

        return tkweight * np.array(tksim) + vtweight * vtsim + rank_fea, tksim, vtsim

    def hybrid_similarity(self, ans_embd, ins_embd, ans, inst):
        return self.qryr.hybrid_similarity(ans_embd, ins_embd, rag_tokenizer.tokenize(ans).split(), rag_tokenizer.tokenize(inst).split())

    @staticmethod
    def _rerank_window(page_size: int, top: int = 0) -> int:
        """Candidate-window size shared by retrieval's block fetch and slice.

        ``retrieval`` reuses this value BOTH as the backend block size and as
        the modulus for extracting a single page from a (re)ranked block::

            req["page"] = global_offset // window   # which block to fetch
            begin       = global_offset %  window   # where the page starts

        For those two to agree the window MUST be an exact multiple of
        ``page_size``; otherwise blocks and pages drift apart and deep
        pagination silently drops results and returns short pages.

        The window targets a provider-friendly pool of ~64 candidates, bounded
        by ``top`` when given (i.e. when an external reranker is active), and is
        always rounded UP to a whole number of pages to preserve the invariant.
        """
        if page_size <= 1:
            return min(30, top) if top > 0 else 30
        window = math.ceil(64 / page_size) * page_size
        if top > 0:
            window = min(window, math.ceil(top / page_size) * page_size)
        return window

    async def retrieval(
        self,
        question: str | None,
        filter_exp: str | None,
        embd_mdl: Any,
        tenant_id: str | list[str],
        kb_names: str | list[str],
        page: int,
        page_size: int,
        similarity_threshold: float | int = 0.2,
        vector_similarity_weight: float | int = 0.3,
        top: int = 1024,
        doc_ids: list[str] | None = None,
        aggs: bool = True,
        rerank_mdl: Any = None,
        highlight: bool | list | None = False,
        rank_feature: dict | None = None,
        search_mode: dict[str, Any] | None = None,
        kb_ids: list[str] | None = None,
        chunk_ids: list[str] | None = None,
        source_reader_id: str | None = None,
        dataset_map_fallback: bool = False,
        must_not: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """
        Args:
            kb_names: 知识库名称列表，用于构建索引名称
            kb_ids: 知识库ID列表，用于ES的kb_id过滤条件。如果不提供，则使用kb_names（仅适用于Milvus）
        """
        if rank_feature is None:
            rank_feature = {PAGERANK_FLD: 10}
        if search_mode is None:
            search_mode = {"sparse": {}} if embd_mdl is None else {"dense": {}}
        _, weight_sparse, weight_dense = _mode_weights(search_mode)
        ranks = {"total": 0, "chunks": [], "doc_aggs": {}}
        # Some storage adapters omit empty predicates. Preserve the explicit
        # empty selection before any query/embedding can broaden it.
        if doc_ids == [] or chunk_ids == []:
            ranks["doc_aggs"] = []
            return ranks
        if not question:
            return ranks

        # Candidate window for block-based pagination. It MUST stay a multiple
        # of page_size so the block fetched (global_offset // RERANK_LIMIT) and
        # the in-block page slice (global_offset % RERANK_LIMIT) stay aligned;
        # see _rerank_window. When an external reranker is active the pool is
        # also bounded by top.
        RERANK_LIMIT = self._rerank_window(page_size, top if rerank_mdl else 0)
        page = max(page, 1)
        global_offset = (page - 1) * page_size
        req = {
            "kb_names": kb_names,
            "doc_ids": doc_ids,
            "page": global_offset // RERANK_LIMIT + 1,
            "size": RERANK_LIMIT,
            "question": question,
            "vector": True,
            "topk": top,
            "similarity": similarity_threshold,
            "available_int": 1,
            "filter_exp": filter_exp,
            "search_mode": search_mode,
            "vector_similarity_weight": vector_similarity_weight,
        }

        if must_not:
            req["must_not"] = must_not
        fallback_scope = None
        if dataset_map_fallback:
            from sqlalchemy import select

            from api.db.db_models import Knowledgebase
            from api.db.services.knowledgebase_service import KnowledgebaseService

            tenants = [tenant_id] if isinstance(tenant_id, str) else tenant_id
            if not source_reader_id or not kb_ids or len(kb_ids) != 1 or len(tenants) != 1 or doc_ids is not None or chunk_ids is not None:
                raise ValueError("Dataset map fallback requires a reader and a single dataset binding")
            fallback_scope = source_reader_id, tenants[0], kb_ids[0]
            stmt = select(Knowledgebase.id).where(Knowledgebase.id == kb_ids[0], Knowledgebase.tenant_id == tenants[0], KnowledgebaseService._visibility_and_status_filter(source_reader_id))
            async with async_db_connection() as db:
                if await db.scalar(stmt) is None:
                    ranks["doc_aggs"] = []
                    return ranks
            req["source_read"] = True
        elif source_reader_id is not None or chunk_ids is not None:
            from api.db.services.document_service import DocumentService

            tenants = [tenant_id] if isinstance(tenant_id, str) else tenant_id
            if not source_reader_id or not kb_ids or len(kb_ids) != 1 or len(tenants) != 1 or not doc_ids:
                raise ValueError("Compiled sources require a reader and a single dataset binding")
            async with async_db_connection() as db:
                live = await DocumentService.get_live_source_ids_async(db, source_reader_id, tenants[0], kb_ids[0], doc_ids)
            doc_ids = [doc for doc in doc_ids if doc in live]
            if not doc_ids:
                ranks["doc_aggs"] = []
                return ranks
            req["doc_ids"] = doc_ids
            req["source_read"] = True
            if chunk_ids is not None:
                # An adjacent entity may have no lexical overlap with the question.
                # Read exact IDs through the normal availability and metadata filters.
                req.update(id=chunk_ids, question="", size=len(chunk_ids), page=1)
        idxnms = index_name(tenant_id, kb_names)
        if kb_ids is not None:
            if not kb_ids:
                return ranks
            bindings = idxnms
            if self.dataStore.db_type() == "serenedb":
                # index_name deduplicates physical tables. Retain each dataset's
                # original owner before joining results across those tables.
                owners = [tenant_id] if isinstance(tenant_id, str) else tenant_id
                if len(owners) == 1:
                    owners = owners * len(kb_ids)
                bindings = [index_name_one(owner, "") for owner in owners]
            if len(bindings) != len(kb_ids):
                raise ValueError("Each selected dataset must have one tenant/name index binding")
            req["kb_ids"] = kb_ids
            req["dataset_indices"] = list(zip(bindings, kb_ids, strict=True))
        if not idxnms:
            logging.warning("No valid index names built: tenant_id=%s, kb_names=%s", tenant_id, kb_names)
            return ranks

        # 优先使用 kb_ids（知识库ID），如果没有则使用 kb_names（仅适用于Milvus场景）
        search_kb_ids = kb_ids if kb_ids else kb_names

        sres = await self.search(req, idxnms, search_kb_ids, embd_mdl, highlight=highlight, rank_feature=rank_feature)
        # Prune before either local scoring or an external reranker sees text.
        if fallback_scope is not None:
            sres = await self._prune_deleted_chunks(sres, kb_ids, source_scope=fallback_scope)
        else:
            sres = await self._prune_deleted_chunks(sres, kb_ids)
        if not sres.ids:
            ranks["doc_aggs"] = []
            return ranks

        if source_reader_id is not None:
            for cid in sres.ids:
                row = sres.field[cid]
                if (
                    (chunk_ids is not None and cid not in chunk_ids)
                    or _chunk_scalar(row.get("kb_id")) not in (kb_ids or ())
                    or (not dataset_map_fallback and _chunk_scalar(row.get("doc_id")) not in (doc_ids or ()))
                    or row.get("available_int") not in (1, "1")
                    or row.get("removed_kwd") not in (None, "", "N")
                    or any(row.get(key) for key in ("knowledge_graph_kwd", "raptor_kwd", "compile_kwd", "toc_kwd"))
                ):
                    raise PermissionError("Invalid compiled source binding")
        sim: list[float] | np.ndarray
        if chunk_ids is not None and not rerank_mdl:
            # Preserve the publication's evidence order without inventing a
            # lexical or vector score for an exact read.
            sres.ids.sort(key=chunk_ids.index)
            sim, tsim, vsim = [0.0] * len(sres.ids), None, None
        elif rerank_mdl and sres.total > 0:
            sim, tsim, vsim = await thread_pool_exec(self.rerank_by_model, rerank_mdl, sres, question, 1 - vector_similarity_weight, vector_similarity_weight, rank_feature=rank_feature)
        else:
            # 使用实际的数据库类型判断
            db_type = self.dataStore.db_type()
            logging.info(f"db_type: {db_type}, sres.total: {sres.total}, query_vector len: {len(sres.query_vector) if sres.query_vector else 0}")
            if db_type == "infinity":
                # Don't need rerank here since Infinity normalizes each way score before fusion.
                sim = [sres.field[id].get("_score", 0.0) for id in sres.ids]
                sim = [s if s is not None else 0.0 for s in sim]
                # The store score already includes pagerank_fea; Infinity returns
                # no separate lexical or vector component to report.
                tsim = vsim = None
            elif db_type == "milvus":
                if req.get("search_mode", {}).get("hybrid"):
                    if "distance" in sres.field and isinstance(sres.field["distance"], list):
                        sim = np.array(sres.field["distance"])
                    else:
                        sim = np.array([sres.field[id].get("_score", 0.0) for id in sres.ids], dtype=np.float64)
                else:
                    # 应用层已经对 BM25 + 向量做了融合，直接使用 _score
                    sim_list = [sres.field[id].get("_score", 0.0) for id in sres.ids]
                    sim = np.array([s if s is not None else 0.0 for s in sim_list], dtype=np.float64)
                # Milvus 每个分块只返回一个分数：没有全文分支时它就是存储计算的 COSINE 相似度；
                # BM25 原始分和融合分无法拆出分量，保持未计算。排序特征在下方另行叠加。
                tsim = None
                vsim = sim.copy() if weight_sparse <= 0 else None
            elif db_type == "serenedb":
                sim, tsim, vsim = self.rerank(sres, question, weight_sparse, weight_dense, rank_feature=rank_feature)
            elif db_type in ["elasticsearch", "opensearch"]:
                if sres.query_vector:
                    knn_scores = await self._knn_scores(sres, idxnms, search_kb_ids, self.get_filters(req))
                    # A document may disappear or become unavailable between the
                    # two reads. Do not invent a zero score for a missing hit.
                    sres.ids = [identifier for identifier in sres.ids if identifier in knn_scores]
                    sim, tsim, vsim = self.rerank_with_knn(sres, question, knn_scores, weight_sparse, weight_dense, rank_feature=rank_feature)
                else:
                    sim, tsim, vsim = self.rerank(sres, question, weight_sparse, weight_dense, rank_feature=rank_feature)
            else:
                # 其它引擎只返回一个（融合）分数，没有可拆分的词项或向量分量
                sim_list = [sres.field[id].get("_score", 0.0) for id in sres.ids]
                sim = np.array([s if s is not None else 0.0 for s in sim_list], dtype=np.float64)
                tsim = vsim = None

            if db_type == "milvus" and rank_feature:
                rank_scores = self._rank_feature_scores(rank_feature, sres)
                sim = sim + rank_scores

        # Already paginated in search function
        sim_np = np.array(sim, dtype=np.float64)
        if sim_np.size == 0:
            ranks["doc_aggs"] = []
            return ranks

        sorted_idx = np.argsort(sim_np * -1, kind="stable")

        # When vector_similarity_weight is 0, similarity_threshold is not meaningful for term-only scores.
        post_threshold = 0.0 if weight_dense <= 0 or (chunk_ids is not None and not rerank_mdl) else similarity_threshold

        valid_idx = [int(i) for i in sorted_idx if sim_np[i] >= post_threshold]
        filtered_count = len(valid_idx)
        ranks["total"] = int(filtered_count)

        if filtered_count == 0:
            ranks["doc_aggs"] = []
            return ranks

        begin = global_offset if chunk_ids is not None else global_offset % RERANK_LIMIT
        end = begin + page_size
        page_idx = valid_idx[begin:end]

        dim = len(sres.query_vector)
        if dim != 768:
            vector_column = f"q_{dim}_vec"
        else:
            vector_column = "vector"
        zero_vector = [0.0] * dim

        for i in page_idx:
            id = sres.ids[i]
            chunk = sres.field[id]
            text = chunk["content_with_weight"]
            dnm = chunk.get("docnm_kwd", "")
            did = chunk.get("doc_id", "")

            position_int = chunk.get("position_int", [])
            d = {
                "chunk_id": id,
                "content_ltks": sres.field[id].get("content_ltks", ""),
                "content_with_weight": text,
                "text": text,
                "doc_id": did,
                "docnm_kwd": dnm,
                "kb_id": sres.field[id]["kb_id"],
                "important_kwd": list(sres.field[id].get("important_kwd", [])),  # todo 临时用list解决important_kwd非标准python类型问题
                "tag_kwd": list(sres.field[id].get("tag_kwd", [])),
                "img_id": sres.field[id].get("img_id", ""),
                "similarity": float(sim_np[i]),
                "vector_similarity": _component_score(vsim, i),
                "term_similarity": _component_score(tsim, i),
                "vector": chunk.get(vector_column, zero_vector),
                "positions": position_int,
                "doc_type_kwd": chunk.get("doc_type_kwd", ""),
                "mom_id": chunk.get("mom_id", ""),
                "row_id": chunk.get("row_id()"),
            }
            if highlight and sres.highlight:
                if id in sres.highlight:
                    d["highlight"] = remove_redundant_spaces(sres.highlight[id])
                else:
                    d["highlight"] = d["text"]
            ranks["chunks"].append(d)

        if aggs:
            for i in valid_idx:
                id = sres.ids[i]
                chunk = sres.field[id]
                dnm = chunk.get("docnm_kwd", "")
                did = chunk.get("doc_id", "")
                if dnm not in ranks["doc_aggs"]:
                    ranks["doc_aggs"][dnm] = {"doc_id": did, "count": 0}
                ranks["doc_aggs"][dnm]["count"] += 1

            ranks["doc_aggs"] = [
                {
                    "doc_name": k,
                    "doc_id": v["doc_id"],
                    "count": v["count"],
                }
                for k, v in sorted(
                    ranks["doc_aggs"].items(),
                    key=lambda x: x[1]["count"] * -1,
                )
            ]
        else:
            ranks["doc_aggs"] = []

        return ranks

    def sql_retrieval(self, sql: str, fetch_size: int = 128, format: str = "json", *, table_name: str = "", kb_ids: list[str] | None = None) -> Any:
        if self.dataStore.db_type() == "serenedb":
            from core.utils.serenedb_conn import SereneDBConnection

            if not isinstance(self.dataStore, SereneDBConnection):
                raise ValueError("Expected the selected SereneDB store")
            return self.dataStore.sql(sql, fetch_size, format, table_name=table_name, kb_ids=kb_ids)

        # from api.settings import chat_logger
        sql = re.sub(r"[ `]+", " ", sql)
        sql = sql.replace("%", "")
        logging.info(f"Get es sql: {sql}")
        replaces = []
        for r in re.finditer(r" ([a-z_]+_l?tks)( like | ?= ?)'([^']+)'", sql):
            fld, v = r.group(1), r.group(3)
            match = f" MATCH({fld}, '{rag_tokenizer.fine_grained_tokenize(rag_tokenizer.tokenize(v))}', 'operator=OR;minimum_should_match=30%') "
            replaces.append((f"{r.group(1)}{r.group(2)}'{r.group(3)}'", match))

        for pattern, replacement in replaces:
            sql = sql.replace(pattern, replacement, 1)
        logging.info(f"To es: {sql}")

        tbl = self.dataStore.sql(sql, fetch_size, format)
        # 检查 Milvus 后端返回的错误格式
        if isinstance(tbl, dict) and "error" in tbl:
            error_msg = tbl.get("error", "Unknown SQL error")
            logging.error(f"SQL failure: {sql} => {error_msg}")
            raise Exception(error_msg)
        return tbl

    def chunk_list(
        self, doc_id: str, tenant_id: str, kb_ids: list[str], max_count: int = 1024, offset: int = 0, fields: list[str] | None = None, sort_by_position: bool = False, retrieve_all: bool = False
    ) -> list[dict[str, Any]]:
        """Keep the default cap; explicit full reads use native scroll on ES/OS.

        GraphRAG retains its separate complete Strong source snapshot contract.
        Other engines page through their search contract and propagate failures.
        """
        from api.db.services.knowledgebase_service import KnowledgebaseService

        if not doc_id or not kb_ids:
            return []
        if retrieve_all and len(kb_ids) != 1:
            raise ValueError("A complete document read requires one dataset binding")
        fields = ["docnm_kwd", "content_with_weight", "img_id"] if fields is None else list(fields)
        condition = {"doc_id": doc_id}

        fields_set = set(fields)
        if sort_by_position:
            for need in ("page_num_int", "position_int", "top_int"):
                if need not in fields_set:
                    fields_set.add(need)
        fields = list(fields_set)

        orderBy = OrderByExpr()
        if sort_by_position:
            orderBy.asc("page_num_int")
            orderBy.asc("position_int")
            orderBy.asc("top_int")

        res = []
        bs = 128

        # db = SessionLocal()
        with db_connection() as db:
            datasets = KnowledgebaseService.get_by_ids(db, kb_ids)
            if not datasets:
                return []
            kb_name, kb_tenant = datasets[0].name, datasets[0].tenant_id
        if retrieve_all and kb_tenant != tenant_id:
            raise PermissionError("Document dataset tenant binding does not match")
        if retrieve_all and offset < 0:
            raise ValueError("A complete document read requires a nonnegative offset")
        if retrieve_all and self.dataStore.db_type() == "milvus":
            # Reuse the existing complete Strong document snapshot. Generic
            # offset queries cannot safely cross Milvus's result-window limit.
            raw_rows = self.dataStore.graph_source_rows(index_name_one(tenant_id, kb_name), kb_ids[0], doc_id)
            rows = self.dataStore.get_fields(raw_rows, fields)
            rows.pop("distance", None)
            return [{**row, "id": identifier} for identifier, row in rows.items()][offset:]
        if retrieve_all and self.dataStore.db_type() in {"elasticsearch", "opensearch"}:
            res = list(self.dataStore.iter_document_chunks(index_name_one(tenant_id, kb_name), kb_ids[0], doc_id, fields))
            if sort_by_position:

                def position(row: dict[str, Any]) -> tuple[float, float, float, str]:
                    values = []
                    for key in ("page_num_int", "position_int", "top_int"):
                        value = row.get(key, 0)
                        while isinstance(value, (list, tuple)):
                            value = value[0] if value else 0
                        values.append(get_float(value))
                    return values[0], values[1], values[2], row["id"]

                res.sort(key=position)
            return res[offset:]
        p = offset
        seen: set[str] = set()
        while retrieve_all or p < max_count:
            limit = bs if retrieve_all else min(bs, max_count - p)
            if limit <= 0:
                break
            milvus_res = self.dataStore.search(fields, [], condition, [], orderBy, p, limit, index_name(tenant_id, [kb_name]), kb_ids)
            dict_chunks = self.dataStore.get_fields(milvus_res, fields)
            # 直接删除系统字段
            system_fields = ["distance"]
            for field in system_fields:
                dict_chunks.pop(field, None)  # 使用pop(key, None)避免KeyError
            for id, doc in dict_chunks.items():
                doc["id"] = id
            if retrieve_all and seen.intersection(dict_chunks):
                raise RuntimeError("Repeated document page in complete chunk read")
            seen.update(dict_chunks)
            if dict_chunks:
                res.extend(dict_chunks.values())
            chunk_count = len(dict_chunks)
            if chunk_count == 0 or chunk_count < limit:
                if retrieve_all and p + chunk_count < self.dataStore.get_total(milvus_res):
                    raise RuntimeError("Incomplete document chunk read")
                break
            p += limit
        return res

    def all_tags(self, tenant_id: str, kb_ids: list[str], S: int = 1000) -> list[tuple[str, int]]:
        """Aggregate each dataset's own index, without retaining detached ORM rows."""
        from api.db.services.knowledgebase_service import KnowledgebaseService

        if not kb_ids:
            return []
        with db_connection() as db:
            datasets = [(kb.id, kb.name) for kb in KnowledgebaseService.get_by_ids(db, list(dict.fromkeys(kb_ids))) if kb.tenant_id == tenant_id]
        counts: dict[str, int] = {}
        for kb_id, name in datasets:
            idx = index_name_one(tenant_id, name)
            if not self.dataStore.index_exist(idx, kb_id):
                continue
            res = self.dataStore.search([], [], {}, [], OrderByExpr(), 0, 0, [idx], [kb_id], ["tag_kwd"])
            for tag, count in self.dataStore.get_aggregation(res, "tag_kwd"):
                counts[tag] = counts.get(tag, 0) + int(count)
        return sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:S]

    def all_tags_in_portion(self, tenant_id: str, kb_ids: list[str], S=1000):
        from api.db.services.knowledgebase_service import KnowledgebaseService

        with db_connection() as db:
            kb = KnowledgebaseService.get_by_ids(db, kb_ids)[0]
        res = self.dataStore.search([], [], {}, [], OrderByExpr(), 0, 0, index_name(tenant_id, [kb.kb_name]), kb_ids, ["tag_kwd"])
        res = self.dataStore.get_aggregation(res, "tag_kwd")
        total = np.sum([c for _, c in res])
        return {t: (c + 1) / (total + S) for t, c in res}

    def tag_content(self, tenant_id: str, kb_ids: list[str], doc, all_tags, topn_tags=3, keywords_topn=30, S=1000):
        from api.db.services.knowledgebase_service import KnowledgebaseService

        with db_connection() as db:
            kb = KnowledgebaseService.get_by_ids(db, kb_ids)[0]
        idx_nm = index_name(tenant_id, [kb.kb_name])
        match_txt = self.qryr.paragraph(doc["title_tks"] + " " + doc["content_ltks"], doc.get("important_kwd", []), keywords_topn)
        res = self.dataStore.search([], [], {}, [match_txt], OrderByExpr(), 0, 0, idx_nm, kb_ids, ["tag_kwd"])
        aggs = self.dataStore.get_aggregation(res, "tag_kwd")
        if not aggs:
            return False
        cnt = np.sum([c for _, c in aggs])
        tag_fea = sorted([(a, round(0.1 * (c + 1) / (cnt + S) / max(1e-6, all_tags.get(a, 0.0001)))) for a, c in aggs], key=lambda x: x[1] * -1)[:topn_tags]
        doc[TAG_FLD] = {a.replace(".", "_"): c for a, c in tag_fea if c > 0}
        return True

    def tag_query(self, question: str, tenant_ids: str | list[str], kb_ids: list[str], all_tags, topn_tags=3, S=1000):
        from api.db.services.knowledgebase_service import KnowledgebaseService

        with db_connection() as db:
            kb = KnowledgebaseService.get_by_ids(db, kb_ids)[0]
        if isinstance(tenant_ids, str):
            idx_nms = index_name(tenant_ids, [kb.kb_name])
        else:
            idx_nms = [index_name(tid, [kb.kb_name]) for tid in tenant_ids]
        match_txt, _ = self.qryr.question(question, min_match=0.0)
        res = self.dataStore.search([], [], {}, [match_txt], OrderByExpr(), 0, 0, idx_nms, kb_ids, ["tag_kwd"])
        aggs = self.dataStore.get_aggregation(res, "tag_kwd")
        if not aggs:
            return {}
        cnt = np.sum([c for _, c in aggs])
        tag_fea = sorted([(a, round(0.1 * (c + 1) / (cnt + S) / max(1e-6, all_tags.get(a, 0.0001)))) for a, c in aggs], key=lambda x: x[1] * -1)[:topn_tags]
        return {a.replace(".", "_"): max(1, c) for a, c in tag_fea}

    async def retrieval_by_toc(self, query: str, chunks: list[dict], tenant_ids: list[str], kb_names: list[str], chat_mdl: Any, topn: int = 6) -> list[dict]:
        """
        基于 TOC (Table of Contents) 的检索增强方法

        Args:
            query: 查询文本
            chunks: 初始检索到的 chunk 列表
            tenant_ids: 租户 ID 列表（支持跨租户共享）
            kb_names: 知识库名称列表（与 tenant_ids 对应）
            chat_mdl: LLM 模型用于 TOC 相关性评分
            topn: 返回的 top N 结果

        Returns:
            重新排序和补充后的 chunks 列表
        """
        from core.prompts.generator import relevant_chunks_with_toc

        if not chunks:
            return []

        from sqlalchemy import select

        from api.db.db_models import Document, Knowledgebase

        # Resolve exactly the winning document's live index. An ID can recur
        # across collections and the first collection need not be the winner.
        ranks: dict[tuple[str, str], float] = defaultdict(float)
        for ck in chunks:
            key = (_chunk_scalar(ck.get("kb_id")), _chunk_scalar(ck.get("doc_id")))
            if all(key):
                ranks[key] += ck["similarity"]
        if not ranks:
            return chunks
        kb_id, doc_id = max(ranks, key=ranks.__getitem__)
        async with async_db_connection() as db:
            kb = await db.scalar(
                select(Knowledgebase)
                .join(Document, Document.kb_id == Knowledgebase.id)
                .where(Knowledgebase.id == kb_id, Knowledgebase.tenant_id.in_(tenant_ids), Knowledgebase.status == "1", Document.id == doc_id, Document.status == "1")
            )
            if kb is None or kb.name not in kb_names:
                return chunks
            index = index_name_one(kb.tenant_id, kb.name)
        condition = {"kb_id": kb_id, "doc_id": doc_id, "toc_kwd": "toc"}
        fields = ["id", "kb_id", "doc_id", "content_with_weight"]
        es_res = await thread_pool_exec(self.dataStore.search, fields, [], condition, [], OrderByExpr(), 0, 128, [index], [kb_id])
        toc = []
        dict_chunks = self.dataStore.get_fields(es_res, fields)
        dict_chunks.pop("distance", None)
        for doc in dict_chunks.values():
            if _chunk_scalar(doc.get("kb_id")) != kb_id or _chunk_scalar(doc.get("doc_id")) != doc_id:
                continue
            try:
                toc.extend(json.loads(doc["content_with_weight"]))
            except Exception as e:
                logging.exception(e)
        if not toc:
            return chunks

        ids = await relevant_chunks_with_toc(query, toc, chat_mdl, topn * 2)
        if not ids:
            return chunks

        vector_size = next((len(hit["vector"]) for hit in chunks if hit.get("vector") is not None), 1024)
        id2idx = {ck["chunk_id"]: i for i, ck in enumerate(chunks) if _chunk_scalar(ck.get("kb_id")) == kb_id and _chunk_scalar(ck.get("doc_id")) == doc_id}
        for cid, sim in ids:
            if not isinstance(cid, str) or not cid:
                continue
            if cid in id2idx:
                chunks[id2idx[cid]]["similarity"] += sim
                continue
            chunk = await thread_pool_exec(self.dataStore.get, cid, index, [kb_id])
            if not chunk or _chunk_scalar(chunk.get("kb_id")) != kb_id or _chunk_scalar(chunk.get("doc_id")) != doc_id:
                continue
            if chunk.get("available_int", 1) in (0, "0") or any(chunk.get(k) for k in ("toc_kwd", "compile_kwd", "knowledge_graph_kwd", "raptor_kwd")):
                continue
            d = {
                "chunk_id": cid,
                "content_ltks": chunk.get("content_ltks") or "",
                "content_with_weight": chunk["content_with_weight"],
                "text": chunk["content_with_weight"],
                "doc_id": doc_id,
                "docnm_kwd": chunk.get("docnm_kwd", ""),
                "kb_id": kb_id,
                "important_kwd": chunk.get("important_kwd", []),
                "mom_id": chunk.get("mom_id"),
                "img_id": chunk.get("img_id", ""),
                "image_id": chunk.get("img_id", ""),
                "similarity": sim,
                # TOC 相关度来自聊天模型，不是词项或向量匹配
                "vector_similarity": None,
                "term_similarity": None,
                "vector": [0.0] * vector_size,
                "positions": chunk.get("position_int", []),
                "doc_type_kwd": chunk.get("doc_type_kwd", ""),
            }
            for k in (f"q_{vector_size}_vec", "vector"):
                if chunk.get(k) is not None and len(chunk[k]) == vector_size:
                    d["vector"] = chunk[k]
                    break
            chunks.append(d)

        return sorted(chunks, key=lambda x: x["similarity"] * -1)[:topn]

    def retrieval_by_children(self, chunks: list[dict[str, Any]], tenant_ids: list[str]) -> list[dict[str, Any]]:
        """Replace matched children with their scoped parent, or retain the children."""
        from sqlalchemy import select

        from api.db.db_models import Document
        from api.db.services.knowledgebase_service import KnowledgebaseService

        if not chunks or not any(isinstance(ck.get("mom_id"), str) and ck["mom_id"].strip() for ck in chunks):
            return list(chunks)

        kb_ids = list(dict.fromkeys(_chunk_scalar(ck.get("kb_id")) for ck in chunks))
        doc_ids = list(dict.fromkeys(_chunk_scalar(ck.get("doc_id")) for ck in chunks))
        with db_connection() as db:
            # Keep each KB bound to its own tenant and index; parent IDs may
            # collide across datasets. Read scalar identities before closing SQL.
            indices = {kb.id: index_name_one(kb.tenant_id, kb.name) for kb in KnowledgebaseService.get_by_ids(db, kb_ids) if kb.tenant_id in tenant_ids and kb.status == "1"}
            live_docs = set(db.execute(select(Document.kb_id, Document.id).where(Document.id.in_(doc_ids), Document.kb_id.in_(indices), Document.status == "1")).tuples())

        parents: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
        result = []
        seen = set()
        for child in chunks:
            kb_id, doc_id = _chunk_scalar(child.get("kb_id")), _chunk_scalar(child.get("doc_id"))
            identity = (kb_id, doc_id, child.get("chunk_id"))
            if identity in seen:
                continue
            seen.add(identity)
            parent_id = child.get("mom_id")
            if not isinstance(parent_id, str) or not parent_id.strip():
                result.append(child)
            elif kb_id in indices and (kb_id, doc_id) in live_docs:
                parents[(kb_id, doc_id, parent_id)].append(child)

        for (kb_id, doc_id, parent_id), children in parents.items():
            if self.dataStore.db_type() == "serenedb":
                from core.utils.serenedb_conn import SereneDBConnection

                if not isinstance(self.dataStore, SereneDBConnection):
                    raise TypeError("SereneDB parent expansion requires the bound document engine")
                parent = None
                for child in children:
                    parent = self.dataStore.source_parent(indices[kb_id], kb_id, doc_id, child["chunk_id"], parent_id)
                    if parent is not None:
                        break
            else:
                parent = self.dataStore.get(parent_id, indices[kb_id], [kb_id])
            if parent is None or _chunk_scalar(parent.get("kb_id")) != kb_id or _chunk_scalar(parent.get("doc_id")) != doc_id:
                # Children already passed SQL and retrieval availability filters.
                # Missing or incorrectly scoped parents must not erase their recall.
                # Stored mothers intentionally have available_int=0; document
                # availability was checked in SQL, not on the mother row.
                logging.warning("Parent chunk unavailable; retaining %d child chunks.", len(children))
                result.extend(children)
                continue
            vector = children[0].get("vector")
            if vector is None:
                vector = next((value for key, value in children[0].items() if key.endswith("_vec")), [0.0] * 1024)
            similarity = float(np.mean([child["similarity"] for child in children]))
            result.append(
                {
                    "chunk_id": parent_id,
                    "content_ltks": " ".join(child["content_ltks"] for child in children),
                    "text": parent["content_with_weight"],
                    "doc_id": doc_id,
                    "docnm_kwd": parent.get("docnm_kwd", ""),
                    "kb_id": kb_id,
                    "important_kwd": [keyword for child in children for keyword in child.get("important_kwd", [])],
                    "image_id": parent.get("img_id", ""),
                    "similarity": similarity,
                    "vector_similarity": _mean_component(children, "vector_similarity"),
                    "term_similarity": _mean_component(children, "term_similarity"),
                    "vector": vector,
                    **({"_citation_vector_chunk_id": children[0].get("_citation_vector_chunk_id", children[0]["chunk_id"])} if self.dataStore.db_type() in {"elasticsearch", "opensearch"} else {}),
                    "positions": parent.get("position_int", []),
                    "doc_type_kwd": parent.get("doc_type_kwd", ""),
                    **({"document_metadata": children[0]["document_metadata"]} if children[0].get("document_metadata") else {}),
                }
            )

        unique: dict[tuple[str, str, str], dict[str, Any]] = {}
        for chunk in sorted(result, key=lambda chunk: -chunk["similarity"]):
            unique.setdefault((_chunk_scalar(chunk.get("kb_id")), _chunk_scalar(chunk.get("doc_id")), chunk["chunk_id"]), chunk)
        return list(unique.values())
