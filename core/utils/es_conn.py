#
#  Copyright 2025 The InfiniFlow Authors. All Rights Reserved.
#
#  Licensed under the Apache License, Version 2.0 (the "License");
#  you may not use this file except in compliance with the License.
#  You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
#  Unless required by applicable law or agreed to in writing, software
#  distributed under the License is distributed on an "AS IS" BASIS,
#  WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#  See the License for the specific language governing permissions and
#  limitations under the License.
#

import copy
import json
import math
import re
import time
from collections.abc import Iterator
from typing import Any

from elastic_transport import ConnectionTimeout
from elasticsearch.helpers import scan
from elasticsearch_dsl import Q, Search, UpdateByQuery

from common.constants import PAGERANK_FLD, TAG_FLD
from common.decorator import singleton
from common.doc_store.doc_store_base import EXACT_SCORE_NO_VECTOR, FusionExpr, MatchDenseExpr, MatchExpr, MatchTextExpr, OrderByExpr
from common.doc_store.es_conn_base import ESConnectionBase
from common.doc_store.pagerank import pagerank_script
from common.doc_store.search_metadata import missing_search_index
from common.float_utils import get_float

ATTEMPT_TIME = 2
MAX_RESULT_WINDOW = 10000
SEARCH_AFTER_BATCH_SIZE = 1000


# Elasticsearch's free-form reason and nested causes can contain the entire
# offending document. Only expose known categories, never source snippets.
_BULK_ERROR_TYPES = {
    "mapper_parsing_exception",
    "document_parsing_exception",
    "illegal_argument_exception",
    "es_rejected_execution_exception",
    "version_conflict_engine_exception",
    "cluster_block_exception",
}


def _bulk_failures(response: Any, documents: list[dict]) -> list[str]:
    items = response.get("items")
    if not isinstance(response.get("errors"), bool) or not isinstance(items, list) or len(items) != len(documents):
        return ["Incomplete Elasticsearch bulk response"]
    failures = []
    for item, document in zip(items, documents, strict=True):
        result = item.get("index") if isinstance(item, dict) else None
        if not isinstance(result, dict) or not isinstance(result.get("status"), int):
            failures.append(f"{document['id']}:invalid bulk item")
            continue
        if 200 <= result["status"] < 300 and result.get("error") is None:
            continue
        category = f"HTTP {result['status']}"
        if len(failures) < 5 and isinstance(result.get("error"), dict):
            kind = result["error"].get("type")
            if isinstance(kind, str) and kind in _BULK_ERROR_TYPES:
                category = kind
        failures.append(f"{document['id']}:{category}")
    if response["errors"] and not failures:
        return ["Elasticsearch bulk write failed without item errors"]
    return failures


@singleton
class ESConnection(ESConnectionBase):
    """
    CRUD operations
    """

    def _es_search_once(self, index_names: list[str], query: dict, track_total_hits: bool) -> Any:
        return self.es.search(
            index=index_names,
            body=query,
            timeout="600s",
            track_total_hits=track_total_hits,
        )

    def _search_with_search_after(self, index_names: list[str], query: dict, offset: int, limit: int):
        q_base = copy.deepcopy(query)
        q_base.pop("from", None)
        q_base.pop("size", None)

        search_after = None
        template_res = None
        collected_hits = []
        remaining_skip = max(0, offset)
        remaining_take = max(0, limit)
        with_aggs = True

        while remaining_skip > 0:
            batch = min(SEARCH_AFTER_BATCH_SIZE, remaining_skip)
            q_iter = copy.deepcopy(q_base)
            q_iter["size"] = batch
            if search_after is not None:
                q_iter["search_after"] = search_after
            if not with_aggs:
                q_iter.pop("aggs", None)
            res = self._es_search_once(index_names, q_iter, track_total_hits=template_res is None)
            if template_res is None:
                template_res = res
            hits = res.get("hits", {}).get("hits", [])
            if not hits:
                break
            next_search_after = hits[-1].get("sort")
            if not next_search_after or next_search_after == search_after:
                break
            search_after = next_search_after
            remaining_skip -= len(hits)
            with_aggs = False
            if len(hits) < batch:
                break

        while remaining_skip <= 0 and remaining_take > 0:
            batch = min(SEARCH_AFTER_BATCH_SIZE, remaining_take)
            q_iter = copy.deepcopy(q_base)
            q_iter["size"] = batch
            if search_after is not None:
                q_iter["search_after"] = search_after
            if not with_aggs:
                q_iter.pop("aggs", None)
            res = self._es_search_once(index_names, q_iter, track_total_hits=template_res is None)
            if template_res is None:
                template_res = res
            hits = res.get("hits", {}).get("hits", [])
            if not hits:
                break
            collected_hits.extend(hits)
            remaining_take -= len(hits)
            next_search_after = hits[-1].get("sort")
            if not next_search_after or next_search_after == search_after:
                break
            search_after = next_search_after
            with_aggs = False
            if len(hits) < batch:
                break

        if template_res is None:
            q_count = copy.deepcopy(q_base)
            q_count["size"] = 0
            template_res = self._es_search_once(index_names, q_count, track_total_hits=True)
        template_res["hits"]["hits"] = collected_hits
        return template_res

    def iter_document_chunks(self, index_name: str, kb_id: str, doc_id: str, fields: list[str]) -> Iterator[dict[str, Any]]:
        """Complete scoped scroll; the SDK clears its cursor on every exit."""
        if not index_name or not kb_id or not doc_id:
            raise ValueError("A document scroll requires an explicit dataset binding")
        body: dict[str, Any] = {"_source": fields or False, "query": {"bool": {"filter": [{"term": {"kb_id": kb_id}}, {"term": {"doc_id": doc_id}}]}}}
        vectors = [field for field in fields if field.endswith("_vec")]
        if vectors:
            body["fields"] = vectors
        for hit in scan(self.es, index=index_name, query=body, size=128, scroll="2m", raise_on_error=True, clear_scroll=True):
            row = self.get_fields({"hits": {"hits": [hit]}}, fields).get(hit["_id"], {})
            yield {**row, "id": hit["_id"]}

    def search(
        self,
        select_fields: list[str],
        highlight_fields: list[str],
        condition: dict,
        match_expressions: list[MatchExpr],
        order_by: OrderByExpr,
        offset: int,
        limit: int,
        index_names: str | list[str],
        knowledgebase_ids: list[str],
        agg_fields: list[str] | None = None,
        rank_feature: dict | None = None,
    ) -> Any:
        """
        Refers to https://www.elastic.co/guide/en/elasticsearch/reference/current/query-dsl.html
        """
        if isinstance(index_names, str):
            index_names = index_names.split(",")
        assert isinstance(index_names, list) and len(index_names) > 0
        assert "_id" not in condition

        bool_query = Q("bool", must=[])
        condition["kb_id"] = knowledgebase_ids
        for k, v in condition.items():
            if k == "must_not":
                if not isinstance(v, dict) or set(v) != {"exists"} or not isinstance(v["exists"], str) or not v["exists"]:
                    raise ValueError("Expected a field name for must_not.exists")
                bool_query.must_not.append(Q("exists", field=v["exists"]))
                continue
            if k == "available_int":
                if v == 0:
                    bool_query.filter.append(Q("range", available_int={"lt": 1}))
                else:
                    bool_query.filter.append(Q("bool", must_not=Q("range", available_int={"lt": 1})))
                continue
            if k == "id":
                if not v:
                    continue
                if isinstance(v, list):
                    bool_query.filter.append(Q("bool", should=[Q("terms", id=v), Q("terms", _id=v)], minimum_should_match=1))
                elif isinstance(v, str) or isinstance(v, int):
                    bool_query.filter.append(Q("bool", should=[Q("term", id=v), Q("term", _id=v)], minimum_should_match=1))
                continue
            if not v:
                continue
            if isinstance(v, list):
                bool_query.filter.append(Q("terms", **{k: v}))
            elif isinstance(v, str) or isinstance(v, int):
                bool_query.filter.append(Q("term", **{k: v}))
            else:
                raise Exception(f"Condition `{k!s}={v!s}` value type is {type(v)!s}, expected to be int, str or list.")

        s = Search()
        # kNN filtering is independent of the lexical retrieval branch.
        scalar_filter = bool_query.to_dict()
        vector_similarity_weight = 1.0
        text_similarity_weight = 1.0
        for m in match_expressions:
            if isinstance(m, FusionExpr) and m.method == "weighted_sum" and "weights" in m.fusion_params:
                assert (
                    len(match_expressions) == 3
                    and isinstance(match_expressions[0], MatchTextExpr)
                    and isinstance(match_expressions[1], MatchDenseExpr)
                    and isinstance(match_expressions[2], FusionExpr)
                )
                weights = m.fusion_params["weights"]
                text_similarity_weight, vector_similarity_weight = (get_float(value) for value in weights.split(","))
        for m in match_expressions:
            if isinstance(m, MatchTextExpr):
                minimum_should_match = m.extra_options.get("minimum_should_match", 0.0)
                if isinstance(minimum_should_match, float):
                    minimum_should_match = str(int(minimum_should_match * 100)) + "%"
                bool_query.must.append(Q("query_string", fields=m.fields, type="best_fields", query=m.matching_text, minimum_should_match=minimum_should_match, boost=1))
                bool_query.boost = text_similarity_weight

            elif isinstance(m, MatchDenseExpr):
                assert bool_query is not None
                if m.extra_options.get("exact"):
                    # Score the complete, already authorized candidate set. ANN
                    # top-k may omit negative or weak lexical candidates.
                    if not condition.get("id") or len(match_expressions) != 1:
                        raise ValueError("Exact vector scoring requires explicit candidate IDs")
                    s = s.query(
                        "script_score",
                        query=scalar_filter,
                        script={
                            "source": f"doc['{m.vector_column_name}'].size() == 0 ? {EXACT_SCORE_NO_VECTOR} : cosineSimilarity(params.vector, '{m.vector_column_name}') + 1.0",
                            "params": {"vector": list(m.embedding_data)},
                        },
                    )
                    continue
                similarity = 0.0
                if "similarity" in m.extra_options:
                    similarity = m.extra_options["similarity"]
                s = s.knn(
                    m.vector_column_name,
                    m.topn,
                    m.topn * 2,
                    query_vector=list(m.embedding_data),
                    filter=scalar_filter,
                    similarity=similarity,
                    boost=vector_similarity_weight,
                )

        if bool_query and rank_feature:
            for fld, sc in rank_feature.items():
                if fld != PAGERANK_FLD:
                    fld = f"{TAG_FLD}.{fld}"
                bool_query.should.append(Q("rank_feature", field=fld, linear={}, boost=sc))

        # Top-level query and kNN are OR-ed by Elasticsearch. A filter-only
        # query alongside dense-only search would return non-vector matches.
        if bool_query and (any(isinstance(expr, MatchTextExpr) for expr in match_expressions) or not any(isinstance(expr, MatchDenseExpr) for expr in match_expressions)):
            s = s.query(bool_query)
        for field in highlight_fields:
            s = s.highlight(field)

        orders = []
        if order_by:
            for field, order in order_by.fields:
                order = "asc" if order == 0 else "desc"
                if field in ["page_num_int", "top_int"]:
                    order_info = {"order": order, "unmapped_type": "float", "mode": "avg", "numeric_type": "double"}
                elif field.endswith("_int") or field.endswith("_flt"):
                    order_info = {"order": order, "unmapped_type": "float"}
                elif field == "id":
                    # Existing indices may map id as text, which cannot be sorted.
                    continue
                else:
                    order_info = {"order": order, "unmapped_type": "keyword"}
                orders.append({field: order_info})
            s = s.sort(*orders)
        if agg_fields:
            for fld in agg_fields:
                s.aggs.bucket(f"aggs_{fld}", "terms", field=fld, size=1000000)

        has_dense = any(isinstance(m, MatchDenseExpr) for m in match_expressions)
        has_explicit_sort = bool(orders)
        use_search_after = limit > 0 and (offset + limit > MAX_RESULT_WINDOW) and has_explicit_sort and not has_dense

        if limit > 0 and not use_search_after:
            s = s[offset : offset + limit]
        # Filter _source to only requested fields for efficiency, and add vector
        # fields to "fields" param so they appear in hit.fields when ES 9.x
        # exclude_source_vectors is enabled (dense_vector not in _source).
        if select_fields:
            s = s.source(select_fields)
        elif any(isinstance(expr, MatchDenseExpr) and expr.extra_options.get("exact") for expr in match_expressions):
            s = s.source(False)
        q = s.to_dict()
        # ES 9.x: dense_vector fields excluded from _source; request them via fields.
        # Note: knn does NOT have a "fields" parameter - adding it inside the knn
        # object causes BadRequestError on ES 9.x. We add "fields" at top level.
        vector_fields = [f for f in (select_fields or []) if f.endswith("_vec")]
        if vector_fields:
            q["fields"] = vector_fields
        self.logger.debug(f"ESConnection.search {index_names!s} query: " + json.dumps(q))

        for i in range(ATTEMPT_TIME):
            try:
                if use_search_after:
                    res = self._search_with_search_after(index_names, q, offset, limit)
                else:
                    # print(json.dumps(q, ensure_ascii=False))
                    res = self._es_search_once(index_names, q, track_total_hits=True)
                if res.get("_shards", {}).get("failed", 0):
                    raise RuntimeError("Partial search shard failure")
                if str(res.get("timed_out", "")).lower() == "true":
                    raise Exception("Es Timeout.")
                self.logger.debug(f"ESConnection.search {index_names!s} res: " + str(res))
                return res
            except ConnectionTimeout:
                self.logger.exception("ES request timeout")
                self._connect()
                continue
            except Exception as e:
                # Only log debug for NotFoundError(accepted when metadata index doesn't exist)
                if "NotFound" in str(e):
                    self.logger.debug(f"ESConnection.search {index_names!s} query: " + str(q) + " - " + str(e))
                else:
                    self.logger.exception(f"ESConnection.search {index_names!s} query: " + str(q) + str(e))
                raise e

        self.logger.error(f"ESConnection.search timeout for {ATTEMPT_TIME} times!")
        raise Exception("ESConnection.search timeout.")

    def insert(self, documents: list[dict], index_name: str, knowledgebase_id: str = None) -> list[str]:
        # Refers to https://www.elastic.co/guide/en/elasticsearch/reference/current/docs-bulk.html
        operations = []
        for d in documents:
            assert "_id" not in d
            assert "id" in d
            d_copy = copy.deepcopy(d)
            d_copy["kb_id"] = knowledgebase_id
            # Use id as _id for uniqueness, also keep "id" as a regular field for sorting
            meta_id = d_copy.get("id", "")
            operations.append({"index": {"_index": index_name, "_id": meta_id}})
            operations.append(d_copy)

        for attempt in range(ATTEMPT_TIME):
            try:
                result = self.es.bulk(index=index_name, operations=operations, refresh="wait_for", timeout="60s")
                return _bulk_failures(result, documents)
            except ConnectionTimeout:
                self.logger.warning("ES bulk request timed out")
                if attempt + 1 < ATTEMPT_TIME:
                    time.sleep(3)
                    self._connect()
            except Exception as error:
                self.logger.warning("ES bulk request failed (%s)", type(error).__name__)
                return ["Elasticsearch bulk request failed"]
        return ["Elasticsearch bulk request timed out"]

    def update(self, condition: dict[str, Any], new_value: dict[str, Any], index_name: str, knowledgebase_id: str, *, allow_missing_index: bool = False) -> bool:
        from common.doc_store.availability import availability_script, availability_search_parents, complete_update_by_query, scoped_chunk_script

        availability = set(new_value) == {"available_int"} and "doc_id" in condition
        doc = copy.deepcopy(new_value)
        doc.pop("id", None)
        condition = {**condition, "kb_id": knowledgebase_id}
        if "id" in condition and isinstance(condition["id"], str):
            if "doc_id" in condition:
                script = scoped_chunk_script(knowledgebase_id, condition["doc_id"], doc)
                response = self.es.update(index=index_name, id=condition["id"], script=script, refresh=True)
                return response.get("result") == "updated"
            # update specific single document
            chunk_id = condition["id"]
            for i in range(ATTEMPT_TIME):
                for k in doc.keys():
                    if "feas" != k.split("_")[-1]:
                        continue
                    try:
                        self.es.update(index=index_name, id=chunk_id, script=f'ctx._source.remove("{k}");')
                    except Exception:
                        self.logger.exception(f"ESConnection.update(index={index_name}, id={chunk_id}, doc={json.dumps(condition, ensure_ascii=False)}) got exception")
                try:
                    self.es.update(index=index_name, id=chunk_id, doc=doc)
                    return True
                except Exception as e:
                    self.logger.exception(f"ESConnection.update(index={index_name}, id={chunk_id}, doc={json.dumps(condition, ensure_ascii=False)}) got exception: " + str(e))
                    break
            return False

        # update unspecific maybe-multiple documents
        bool_query = Q("bool")
        for k, v in condition.items():
            if not isinstance(k, str) or (not v and not isinstance(v, (int, float))):
                continue
            if k == "exists":
                bool_query.filter.append(Q("exists", field=v))
                continue
            if isinstance(v, list):
                bool_query.filter.append(Q("terms", **{k: v}))
            elif isinstance(v, (str, int)) or (isinstance(v, float) and math.isfinite(v)):
                bool_query.filter.append(Q("term", **{k: v}))
            else:
                raise Exception(f"Condition `{k!s}={v!s}` value type is {type(v)!s}, expected to be int, str or list.")
        scripts = []
        params = {}
        rename_tag = set(new_value) == {"remove", "add"} and isinstance(new_value["add"], dict) and "tag_kwd" in new_value["add"]
        if rename_tag:
            source, target = condition.get("tag_kwd"), new_value["add"]["tag_kwd"]
            if not source or not target or new_value["remove"] != {"tag_kwd": source}:
                raise ValueError("Invalid tag replacement")
            scripts.append(
                "def tags = ctx._source.tag_kwd;"
                "if (tags instanceof String) { tags = [tags]; ctx._source.tag_kwd = tags; }"
                "tags.removeIf(tag -> tag == params.source);"
                "if (!tags.contains(params.target)) { tags.add(params.target); }"
            )
            params.update(source=source, target=target)
            new_value = {}
        for k, v in new_value.items():
            if k == "remove":
                if isinstance(v, str):
                    scripts.append(f"ctx._source.remove('{v}');")
                if isinstance(v, dict):
                    for kk, vv in v.items():
                        scripts.append(f"int i=ctx._source.{kk}.indexOf(params.p_{kk});ctx._source.{kk}.remove(i);")
                        params[f"p_{kk}"] = vv
                continue
            if k == "add":
                if isinstance(v, dict):
                    for kk, vv in v.items():
                        scripts.append(f"ctx._source.{kk}.add(params.pp_{kk});")
                        params[f"pp_{kk}"] = vv.strip()
                continue
            if not isinstance(k, str) or (not v and not isinstance(v, (int, float))):
                continue
            if isinstance(v, str):
                v = re.sub(r"(['\n\r]|\\.)", " ", v)
                params[f"pp_{k}"] = v
                scripts.append(f"ctx._source.{k}=params.pp_{k};")
            elif isinstance(v, (int, float)):
                if isinstance(v, float) and not math.isfinite(v):
                    raise ValueError("Expected a finite update value")
                scripts.append(f"ctx._source.{k}=params.pp_{k};")
                params[f"pp_{k}"] = v
            elif isinstance(v, list):
                scripts.append(f"ctx._source.{k}=params.pp_{k};")
                params[f"pp_{k}"] = json.dumps(v, ensure_ascii=False)
            else:
                raise ValueError(f"Unsupported update value type: {type(v).__name__}")
        if not scripts:
            raise ValueError("No supported fields for update by query")
        ubq = UpdateByQuery(index=index_name).using(self.es).query(bool_query)
        ubq = ubq.script(source="".join(scripts), params=params)
        ubq = ubq.params(refresh=True)
        ubq = ubq.params(slices=5)
        ubq = ubq.params(conflicts="proceed")

        for _ in range(ATTEMPT_TIME):
            try:
                if availability:
                    parents = availability_search_parents(self.es, index_name, bool_query.to_dict())
                    ubq = ubq.script(**availability_script(int(new_value["available_int"]), parents))
                response = ubq.execute()
                if rename_tag:
                    result = response.to_dict()
                    return not result["timed_out"] and not result["failures"] and result["version_conflicts"] == 0 and result["total"] == result["updated"] + result["noops"]
                if availability or allow_missing_index:
                    return complete_update_by_query(response, allow_empty=allow_missing_index and not availability)
                return True
            except ConnectionTimeout:
                self.logger.exception("ES request timeout")
                time.sleep(3)
                self._connect()
                continue
            except Exception as e:
                if allow_missing_index and not availability and missing_search_index(e, index_name):
                    return True
                self.logger.error("ESConnection.update got exception: " + str(e) + "\n".join(scripts))
                break
        return False

    def adjust_chunk_pagerank_fea(
        self,
        chunk_id: str,
        index_name: str,
        knowledgebase_id: str,
        delta: float,
        min_w: float = 0.0,
        max_w: float = 100.0,
        row_id: int | None = None,
    ) -> bool:
        if not knowledgebase_id or not chunk_id or not index_name:
            return False
        script = pagerank_script(knowledgebase_id, chunk_id, delta, min_w, max_w)
        try:
            # A transport timeout may follow a committed increment. Only the
            # primary shard can safely retry a version conflict.
            response = self.es.update(index=index_name, id=chunk_id, retry_on_conflict=3, script=script)
            return response.get("result") == "updated"
        except Exception:
            self.logger.exception("Chunk feedback not confirmed for %s in %s", chunk_id, index_name)
            return False

    def delete(self, condition: dict, index_name: str, knowledgebase_id: str) -> int:
        assert "_id" not in condition
        condition["kb_id"] = knowledgebase_id

        # Build a bool query that combines id filter with other conditions
        bool_query = Q("bool")

        # Handle chunk IDs if present
        if "id" in condition:
            chunk_ids = condition["id"]
            if not isinstance(chunk_ids, list):
                chunk_ids = [chunk_ids]
            if chunk_ids:
                # Filter by specific chunk IDs
                bool_query.filter.append(Q("ids", values=chunk_ids))
            # If chunk_ids is empty, we don't add an ids filter - rely on other conditions

        # Add all other conditions as filters
        for k, v in condition.items():
            if k == "id":
                continue  # Already handled above
            if k == "exists":
                bool_query.filter.append(Q("exists", field=v))
            elif k == "must_not":
                if isinstance(v, dict):
                    for kk, vv in v.items():
                        if kk == "exists":
                            bool_query.must_not.append(Q("exists", field=vv))
            elif isinstance(v, list):
                bool_query.must.append(Q("terms", **{k: v}))
            elif isinstance(v, str) or isinstance(v, int):
                bool_query.must.append(Q("term", **{k: v}))
            elif v is not None:
                raise Exception("Condition value must be int, str or list.")

        # If no filters were added, use match_all (for tenant-wide operations)
        if not bool_query.filter and not bool_query.must and not bool_query.must_not:
            qry = Q("match_all")
        else:
            qry = bool_query
        self.logger.debug("ESConnection.delete query: " + json.dumps(qry.to_dict()))
        for _ in range(ATTEMPT_TIME):
            try:
                res = self.es.delete_by_query(index=index_name, body=Search().query(qry).to_dict(), refresh=True)
                return res["deleted"]
            except ConnectionTimeout:
                self.logger.exception("ES request timeout")
                time.sleep(3)
                self._connect()
                continue
            except Exception as e:
                self.logger.warning("ESConnection.delete got exception: " + str(e))
                if re.search(r"(not_found)", str(e), re.IGNORECASE):
                    return 0
        return 0

    """
    Helper functions for search result
    """

    def get_fields(self, res, fields: list[str]) -> dict[str, dict]:
        res_fields = {}
        if not fields:
            return {}
        hits = res.get("hits", {}).get("hits", [])
        for hit in hits:
            doc_id = hit.get("_id")
            d = hit.get("_source", {})
            # Keep hit-level id/_score visible to get_fields callers: the rerank
            # fusion in Dealer and the KG similarity thresholds read _score from
            # here, and _source never carries these metadata fields.
            d = {**d, "id": doc_id, "_score": hit.get("_score")}
            # Also extract fields from ES "fields" response (used by dense_vector in ES 9.x)
            hit_fields = hit.get("fields", {})
            m = {}
            for n in fields:
                # First check _source
                if d.get(n) is not None:
                    m[n] = d.get(n)
                # Then check fields (ES 9.x stores dense_vector here, not in _source)
                elif n in hit_fields:
                    vals = hit_fields[n]
                    # ES fields response wraps dense_vector in 2 levels: [[v1,v2,...]] -> [v1,v2,...]
                    if isinstance(vals, list) and len(vals) == 1:
                        vals = vals[0]
                    m[n] = vals
            for n, v in m.items():
                if isinstance(v, list):
                    m[n] = v
                    continue
                if n == "available_int" and isinstance(v, (int, float)):
                    m[n] = v
                    continue
                if not isinstance(v, str):
                    m[n] = str(m[n])
                # if n.find("tks") > 0:
                #     m[n] = remove_redundant_spaces(m[n])

            if m:
                res_fields[doc_id] = m
        return res_fields
