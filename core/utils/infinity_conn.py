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
import re
from threading import Lock
from typing import Any

import pandas as pd
from infinity.common import InfinityException, SortType
from infinity.errors import ErrorCode

from common.constants import PAGERANK_FLD, TAG_FLD
from common.decorator import singleton
from common.doc_store.doc_store_base import FusionExpr, MatchDenseExpr, MatchExpr, MatchTextExpr, OrderByExpr
from common.doc_store.infinity_conn_base import COMPILATION_LIST_FIELDS, InfinityConnectionBase

_PAGERANK_LOCKS = tuple(Lock() for _ in range(64))


def _read_compilation_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return value
    if not isinstance(value, str) or not value:
        return []
    if value.lstrip().startswith("["):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            pass  # A legacy identifier can start with a bracket.
        else:
            if isinstance(parsed, list):
                return parsed
    return [item for item in value.split("###") if item]


def _write_compilation_list(key: str, value: Any, columns: dict[str, tuple[str, Any]]) -> str:
    if not isinstance(value, list | tuple | set) or any(not isinstance(item, str) or not item for item in value):
        raise ValueError(f"Expected a list of strings for {key}")
    items = sorted(value) if isinstance(value, set) else list(value)
    kind = columns.get(key, ("", None))[0].lower()
    if kind == "json":
        return json.dumps(items, ensure_ascii=False)
    if kind == "varchar" and not any("###" in item for item in items):
        return "###".join(items)
    raise ValueError(f"Cannot encode compilation column {key}")


@singleton
class InfinityConnection(InfinityConnectionBase):
    """
    Dataframe and fields convert
    """

    @staticmethod
    def field_keyword(field_name: str):
        # Treat "*_kwd" tag-like columns as keyword lists except knowledge_graph_kwd; source_id is also keyword-like.
        if field_name == "source_id" or (field_name.endswith("_kwd") and field_name not in ["knowledge_graph_kwd", "docnm_kwd", "important_kwd", "question_kwd", "parent_kwd", "scope_kwd"]):
            return True
        return False

    def convert_select_fields(self, output_fields: list[str]) -> list[str]:
        need_empty_count = "important_kwd" in output_fields
        for i, field in enumerate(output_fields):
            if field in ["docnm_kwd", "title_tks", "title_sm_tks"]:
                output_fields[i] = "docnm"
            elif field in ["important_kwd", "important_tks"]:
                output_fields[i] = "important_keywords"
            elif field in ["question_kwd", "question_tks"]:
                output_fields[i] = "questions"
            elif field in ["content_with_weight", "content_ltks", "content_sm_ltks"]:
                output_fields[i] = "content"
            elif field in ["authors_tks", "authors_sm_tks"]:
                output_fields[i] = "authors"
        if need_empty_count and "important_kwd_empty_count" not in output_fields:
            output_fields.append("important_kwd_empty_count")
        return list(set(output_fields))

    @staticmethod
    def convert_matching_field(field_weight_str: str) -> str:
        tokens = field_weight_str.split("^")
        field = tokens[0]
        if field == "docnm_kwd" or field == "title_tks":
            field = "docnm@ft_docnm_rag_coarse"
        elif field == "title_sm_tks":
            field = "docnm@ft_docnm_rag_fine"
        elif field == "important_kwd":
            field = "important_keywords@ft_important_keywords_rag_coarse"
        elif field == "important_tks":
            field = "important_keywords@ft_important_keywords_rag_fine"
        elif field == "question_kwd":
            field = "questions@ft_questions_rag_coarse"
        elif field == "question_tks":
            field = "questions@ft_questions_rag_fine"
        elif field == "content_with_weight" or field == "content_ltks":
            field = "content@ft_content_rag_coarse"
        elif field == "content_sm_ltks":
            field = "content@ft_content_rag_fine"
        elif field == "authors_tks":
            field = "authors@ft_authors_rag_coarse"
        elif field == "authors_sm_tks":
            field = "authors@ft_authors_rag_fine"
        elif field == "tag_kwd":
            field = "tag_kwd@ft_tag_kwd_whitespace__"
        tokens[0] = field
        return "^".join(tokens)

    """
    CRUD operations
    """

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
    ) -> tuple[pd.DataFrame, int]:
        """
        BUG: Infinity returns empty for a highlight field if the query string doesn't use that field.
        """
        if isinstance(index_names, str):
            index_names = index_names.split(",")
        assert isinstance(index_names, list) and len(index_names) > 0
        inf_conn = self.connPool.get_conn()
        try:
            db_instance = inf_conn.get_database(self.dbName)
            df_list = []
            table_list = []
            output = select_fields.copy()
            output = self.convert_select_fields(output)
            if agg_fields is None:
                agg_fields = []
            for essential_field in ["id"] + agg_fields:
                if essential_field not in output:
                    output.append(essential_field)
            score_func = ""
            score_column = ""
            for matchExpr in match_expressions:
                if isinstance(matchExpr, MatchTextExpr):
                    score_func = "score()"
                    score_column = "SCORE"
                    break
            if not score_func:
                for matchExpr in match_expressions:
                    if isinstance(matchExpr, MatchDenseExpr):
                        score_func = "similarity()"
                        score_column = "SIMILARITY"
                        break
            if match_expressions:
                if score_func and score_func not in output:
                    output.append(score_func)
                if PAGERANK_FLD not in output:
                    output.append(PAGERANK_FLD)
            output = [f for f in output if f and f != "_score"]
            if limit <= 0:
                # ElasticSearch default limit is 10000
                limit = 10000

            # Prepare expressions common to all tables
            filter_cond = None
            list_chunks = bool(condition and condition.get("doc_id") and condition.get("must_not") == {"exists": "compile_kwd"})
            scoped = "scope_kwd" in output or "scope_kwd" in (condition or {})
            per_table = list_chunks or scoped or bool(COMPILATION_LIST_FIELDS.intersection(condition or {}))
            if condition and not per_table:
                # For metadata table (ragflow_doc_meta_), keep kb_id filter
                # For chunk tables, remove kb_id filter as they use table separation per KB
                is_meta_table = any(indexName.startswith("ragflow_doc_meta_") for indexName in index_names)
                if not is_meta_table:
                    condition = {k: v for k, v in condition.items() if k != "kb_id"}

                table_found = False
                for indexName in index_names:
                    for kb_id in knowledgebase_ids:
                        # Empty kb_id means use the index_name directly (metadata tables)
                        table_name = indexName if not kb_id else f"{indexName}_{kb_id}"
                        try:
                            table_instance = db_instance.get_table(table_name)
                        except InfinityException as exc:
                            if exc.error_code != ErrorCode.TABLE_NOT_EXIST:
                                raise
                            continue
                        # Only a confirmed absent table represents an unparsed
                        # dataset. Schema/transport failures must reach callers.
                        filter_cond = self.equivalent_condition_to_str(condition, table_instance)
                        table_found = True
                        break
                    if table_found:
                        break
                if not table_found:
                    self.logger.error(f"No valid tables found for indexNames {index_names} and knowledgebaseIds {knowledgebase_ids}")
                    return pd.DataFrame(), 0

            match_expressions = copy.deepcopy(match_expressions)
            for matchExpr in match_expressions:
                if isinstance(matchExpr, MatchTextExpr):
                    if filter_cond and "filter" not in matchExpr.extra_options:
                        matchExpr.extra_options.update({"filter": filter_cond})
                    matchExpr.fields = [self.convert_matching_field(field) for field in matchExpr.fields]
                    minimum_should_match = matchExpr.extra_options.get("minimum_should_match", 0.0)
                    if isinstance(minimum_should_match, float):
                        str_minimum_should_match = str(int(minimum_should_match * 100)) + "%"
                        matchExpr.extra_options["minimum_should_match"] = str_minimum_should_match

                    # Add rank_feature support
                    if rank_feature and "rank_features" not in matchExpr.extra_options:
                        # Convert rank_feature dict to Infinity's rank_features string format
                        # Format: "field^feature_name^weight,field^feature_name^weight"
                        rank_features_list = []
                        for feature_name, weight in rank_feature.items():
                            # Use TAG_FLD as the field containing rank features
                            rank_features_list.append(f"{TAG_FLD}^{feature_name}^{weight}")
                        if rank_features_list:
                            matchExpr.extra_options["rank_features"] = ",".join(rank_features_list)

                    for k, v in matchExpr.extra_options.items():
                        if not isinstance(v, str):
                            matchExpr.extra_options[k] = str(v)
                    self.logger.debug(f"INFINITY search MatchTextExpr: {json.dumps(matchExpr.__dict__)}")
                elif isinstance(matchExpr, MatchDenseExpr):
                    # Dense candidates share scalar/document constraints, but
                    # must not require a lexical hit in hybrid/fusion searches.
                    if filter_cond and "filter" not in matchExpr.extra_options:
                        matchExpr.extra_options.update({"filter": filter_cond})
                    for k, v in matchExpr.extra_options.items():
                        if not isinstance(v, str):
                            matchExpr.extra_options[k] = str(v)
                    similarity = matchExpr.extra_options.get("similarity")
                    if similarity:
                        matchExpr.extra_options["threshold"] = similarity
                        del matchExpr.extra_options["similarity"]
                    self.logger.debug(f"INFINITY search MatchDenseExpr: {json.dumps(matchExpr.__dict__)}")
                elif isinstance(matchExpr, FusionExpr):
                    if matchExpr.method == "weighted_sum":
                        # The default is "minmax" which gives a zero score for the last doc.
                        matchExpr.fusion_params["normalize"] = "atan"
                    self.logger.debug(f"INFINITY search FusionExpr: {json.dumps(matchExpr.__dict__)}")

            order_by_expr_list = []
            if order_by.fields:
                for order_field in order_by.fields:
                    if order_field[1] == 0:
                        order_by_expr_list.append((order_field[0], SortType.Asc))
                    else:
                        order_by_expr_list.append((order_field[0], SortType.Desc))

            total_hits_count = 0
            # Scatter search tables and gather the results
            for indexName in index_names:
                for knowledgebaseId in knowledgebase_ids:
                    # Empty knowledgebaseId means use the index_name directly (metadata tables)
                    table_name = indexName if not knowledgebaseId else f"{indexName}_{knowledgebaseId}"
                    try:
                        table_instance = db_instance.get_table(table_name)
                    except InfinityException as exc:
                        if exc.error_code != ErrorCode.TABLE_NOT_EXIST:
                            raise
                        continue
                    table_list.append(table_name)
                    table_output = output
                    project_doc = False
                    if per_table:
                        # Before dataset aggregation, structure rows could only
                        # belong to documents. Never omit other predicates.
                        columns = {n: (ty, default) for n, ty, default, _ in table_instance.show_columns().rows()}
                        criteria = condition or {}
                        if scoped and "scope_kwd" not in columns:
                            if not {"id", "kb_id", "doc_id"} <= columns.keys():
                                raise ValueError("Invalid legacy chunk table")
                            if "scope_kwd" in criteria:
                                value = criteria["scope_kwd"]
                                choices = value if isinstance(value, list | tuple) else [value]
                                if any(not isinstance(item, str) or not item.strip() for item in choices):
                                    raise ValueError("Invalid scope_kwd filter")
                                if "doc" not in choices:
                                    continue
                                criteria = {k: v for k, v in criteria.items() if k != "scope_kwd"}
                            if "scope_kwd" in output:
                                project_doc = True
                                table_output = [k for k in output if k != "scope_kwd"]
                        filter_cond = self.equivalent_condition_to_str(criteria, read_legacy_chunks=list_chunks, columns=columns)
                    builder = table_instance.output(table_output)
                    if len(match_expressions) > 0:
                        for matchExpr in match_expressions:
                            if isinstance(matchExpr, MatchTextExpr | MatchDenseExpr):
                                options = matchExpr.extra_options.copy()
                                if per_table and filter_cond:
                                    extra = options.get("filter")
                                    options["filter"] = f"({extra}) AND ({filter_cond})" if extra else filter_cond
                            if isinstance(matchExpr, MatchTextExpr):
                                fields = ",".join(matchExpr.fields)
                                self.logger.info(f"INFINITY search match_text: {matchExpr.matching_text}")
                                builder = builder.match_text(
                                    fields,
                                    matchExpr.matching_text,
                                    matchExpr.topn,
                                    options,
                                )
                            elif isinstance(matchExpr, MatchDenseExpr):
                                builder = builder.match_dense(
                                    matchExpr.vector_column_name,
                                    matchExpr.embedding_data,
                                    matchExpr.embedding_data_type,
                                    matchExpr.distance_type,
                                    matchExpr.topn,
                                    options,
                                )
                            elif isinstance(matchExpr, FusionExpr):
                                builder = builder.fusion(matchExpr.method, matchExpr.topn, matchExpr.fusion_params)
                    else:
                        if filter_cond and len(filter_cond) > 0:
                            builder.filter(filter_cond)
                    if order_by.fields:
                        builder.sort(order_by_expr_list)
                    # Fetch enough candidates from every table, then apply
                    # the caller's offset once after the global score merge.
                    if match_expressions:
                        builder.offset(0).limit(offset + limit)
                    else:
                        builder.offset(offset).limit(limit)
                    kb_res, extra_result = builder.option({"total_hits_count": True}).to_df()
                    if project_doc:
                        kb_res["scope_kwd"] = "doc"
                    if extra_result:
                        total_hits_count += int(extra_result["total_hits_count"])
                    self.logger.debug(f"INFINITY search table: {table_name!s}, result: {kb_res!s}")
                    df_list.append(kb_res)
        finally:
            self.connPool.release_conn(inf_conn)
        res = self.concat_dataframes(df_list, output)
        if match_expressions and score_column:
            res["_score"] = res[score_column] + res[PAGERANK_FLD]
            res = res.sort_values(by=["_score", "id"], ascending=[False, True]).reset_index(drop=True)
            res = res.iloc[offset : offset + limit].reset_index(drop=True)
        self.logger.debug(f"INFINITY search final result: {res!s}")
        return res, total_hits_count

    def get(self, chunk_id: str, index_name: str | list[str], knowledgebase_ids: list[str]) -> dict | None:
        if not knowledgebase_ids:
            return None
        if not chunk_id.strip() or any(not kb_id.strip() for kb_id in knowledgebase_ids):
            raise ValueError("Chunk and dataset IDs must be non-empty")
        if len(set(knowledgebase_ids)) != len(knowledgebase_ids):
            raise ValueError("Duplicate dataset scope")
        # REST chunk consumers pass the list returned by search.index_name().
        indices = [index_name] if isinstance(index_name, str) else index_name
        if not indices or any(not index.strip() for index in indices):
            raise ValueError("Index names must be non-empty")
        if len(indices) == 1:
            bindings = [(indices[0], kb_id) for kb_id in knowledgebase_ids]
        elif len(indices) == len(knowledgebase_ids):
            bindings = list(zip(indices, knowledgebase_ids, strict=True))
        else:
            raise ValueError("Dataset/index binding is ambiguous")
        escaped_id = chunk_id.replace("'", "''")
        inf_conn = self.connPool.get_conn()
        try:
            db_instance = inf_conn.get_database(self.dbName)
            df_list = []
            table_list = []
            for index, knowledgebase_id in bindings:
                is_metadata = index.startswith("multirag_doc_meta_")
                table_name = index if is_metadata else f"{index}_{knowledgebase_id}"
                predicate = f"id = '{escaped_id}'"
                if is_metadata:
                    escaped_kb_id = knowledgebase_id.replace("'", "''")
                    predicate += f" AND kb_id = '{escaped_kb_id}'"
                table_list.append(table_name)
                try:
                    table_instance = db_instance.get_table(table_name)
                except InfinityException as exc:
                    if exc.error_code != ErrorCode.TABLE_NOT_EXIST:
                        raise
                    self.logger.warning(f"Table not found: {table_name}, this dataset isn't created in Infinity. Maybe it is created in other document engine.")
                    continue
                kb_res, _ = table_instance.output(["*"]).filter(predicate).to_df()
                self.logger.debug(f"INFINITY get table: {table_list!s}, result: {kb_res!s}")
                df_list.append(kb_res)
        finally:
            self.connPool.release_conn(inf_conn)
        res = self.concat_dataframes(df_list, ["id"])
        fields = set(res.columns.tolist())
        for field in [
            "docnm_kwd",
            "title_tks",
            "title_sm_tks",
            "important_kwd",
            "important_tks",
            "question_kwd",
            "question_tks",
            "content_with_weight",
            "content_ltks",
            "content_sm_ltks",
            "authors_tks",
            "authors_sm_tks",
        ]:
            fields.add(field)
        res_fields = self.get_fields(res, list(fields))
        chunk = res_fields.get(chunk_id)
        if chunk is not None:
            chunk["id"] = chunk_id
        return chunk

    def insert(self, documents: list[dict], index_name: str, knowledgebase_id: str = None) -> list[str]:
        """
        # Save input to file to test inserting from file in GO
        import datetime
        import os
        debug_file = os.path.join("/var/infinity/tmp", f"insert_{index_name}_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.json")
        with open(debug_file, 'w') as f:
            json.dump({
                "table_name": index_name,
                "knowledgebase_id": knowledgebase_id,
                "chunks": documents
            }, f, indent=2)
        self.logger.debug(f"Saved insert input to {debug_file}")
        """

        inf_conn = self.connPool.get_conn()
        try:
            db_instance = inf_conn.get_database(self.dbName)
            # Empty knowledgebase_id means use the index_name directly (metadata tables)
            table_name = index_name if not knowledgebase_id else f"{index_name}_{knowledgebase_id}"
            try:
                table_instance = db_instance.get_table(table_name)
            except InfinityException as e:
                # src/common/status.cppm, kTableNotExist = 3022
                if e.error_code != ErrorCode.TABLE_NOT_EXIST:
                    raise
                vector_size = 0
                patt = re.compile(r"q_(?P<vector_size>\d+)_vec")
                for k in documents[0].keys():
                    m = patt.match(k)
                    if m:
                        vector_size = int(m.group("vector_size"))
                        break
                if vector_size == 0:
                    raise ValueError("Cannot infer vector size from documents")

                # Determine parser_id from document structure
                # Table parser documents have 'chunk_data' field
                parser_id = None
                if "chunk_data" in documents[0] and isinstance(documents[0].get("chunk_data"), dict):
                    from common.constants import ParserType

                    parser_id = ParserType.TABLE.value
                    self.logger.debug("Detected TABLE parser from document structure")

                self._create_idx(inf_conn, index_name, knowledgebase_id, vector_size, parser_id)
                table_instance = db_instance.get_table(table_name)

            # embedding fields can't have a default value....
            embedding_clmns = []
            clmns = {n: (ty, default) for n, ty, default, _ in table_instance.show_columns().rows()}
            for n, (ty, _) in clmns.items():
                r = re.search(r"Embedding\([a-z]+,([0-9]+)\)", ty)
                if not r:
                    continue
                embedding_clmns.append((n, int(r.group(1))))

            docs = copy.deepcopy(documents)
            for d in docs:
                assert "_id" not in d
                if not isinstance(d.get("id"), str) or not d["id"].strip():
                    raise ValueError("Missing Infinity row ID")
                if knowledgebase_id and "kb_id" in d and d["kb_id"] not in (knowledgebase_id, [knowledgebase_id]):
                    raise ValueError("Chunk belongs to another dataset")
                if "scope_kwd" in d and "scope_kwd" not in clmns:
                    if d.pop("scope_kwd") != "doc":
                        raise ValueError("Missing Infinity scope_kwd column")
                for k, v in list(d.items()):
                    if v is None and k not in {"extra", "meta_fields"}:
                        del d[k]
                    elif k in COMPILATION_LIST_FIELDS:
                        d[k] = _write_compilation_list(k, v, clmns)
                    elif k == "docnm_kwd":
                        d["docnm"] = v
                    elif k == "title_kwd":
                        if not d.get("docnm_kwd"):
                            d["docnm"] = self.list2str(v)
                    elif k == "title_sm_tks":
                        if not d.get("docnm_kwd"):
                            d["docnm"] = self.list2str(v)
                    elif k == "important_kwd":
                        if isinstance(v, list):
                            empty_count = sum(1 for kw in v if kw == "")
                            tokens = [kw for kw in v if kw != ""]
                            d["important_keywords"] = self.list2str(tokens, ",")
                            d["important_kwd_empty_count"] = empty_count
                        else:
                            d["important_keywords"] = self.list2str(v, ",")
                    elif k == "important_tks":
                        if not d.get("important_kwd"):
                            d["important_keywords"] = v
                    elif k == "content_with_weight":
                        d["content"] = v
                    elif k == "content_ltks":
                        if not d.get("content_with_weight"):
                            d["content"] = v
                    elif k == "content_sm_ltks":
                        if not d.get("content_with_weight"):
                            d["content"] = v
                    elif k == "authors_tks":
                        d["authors"] = v
                    elif k == "authors_sm_tks":
                        if not d.get("authors_tks"):
                            d["authors"] = v
                    elif k == "question_kwd":
                        d["questions"] = self.list2str(v, "\n")
                    elif k == "question_tks":
                        if not d.get("question_kwd"):
                            d["questions"] = self.list2str(v)
                    elif self.field_keyword(k):
                        if isinstance(v, list):
                            d[k] = "###".join(v)
                        else:
                            d[k] = v
                    elif re.search(r"_feas$", k):
                        d[k] = json.dumps(v)
                    elif k == "extra":
                        d[k] = json.dumps(v) if isinstance(v, dict) else v if v else ""
                    elif k == "chunk_data":
                        # Convert data dict to JSON string for storage
                        if isinstance(v, dict):
                            d[k] = json.dumps(v)
                        else:
                            d[k] = v
                    elif k == "kb_id":
                        if isinstance(d[k], list):
                            d[k] = d[k][0]  # since d[k] is a list, but we need a str
                    elif k == "position_int":
                        assert isinstance(v, list)
                        arr = [num for row in v for num in row]
                        d[k] = "_".join(f"{num:08x}" for num in arr)
                    elif k in ["page_num_int", "top_int"]:
                        assert isinstance(v, list)
                        d[k] = "_".join(f"{num:08x}" for num in v)
                    elif k == "meta_fields":
                        if isinstance(v, dict):
                            d[k] = json.dumps(v, ensure_ascii=False)
                        else:
                            d[k] = v if v else "{}"
                    else:
                        d[k] = v
                # RAPTOR shares Milvus's primary-key alias with other stores.
                d.pop("pk", None)
                for k in [
                    "docnm_kwd",
                    "title_tks",
                    "title_sm_tks",
                    "important_kwd",
                    "important_tks",
                    "content_with_weight",
                    "content_ltks",
                    "content_sm_ltks",
                    "authors_tks",
                    "authors_sm_tks",
                    "question_kwd",
                    "question_tks",
                ]:
                    if k in d:
                        del d[k]

                for n, vs in embedding_clmns:
                    if n not in d:
                        d[n] = [0] * vs
                    elif not isinstance(d[n], list | tuple) or len(d[n]) != vs:
                        raise ValueError(f"Invalid vector dimension for {n}")
                if any(re.fullmatch(r"q_\d+_vec", key) and key not in clmns for key in d):
                    raise ValueError("Unknown Infinity vector column")
            ids = ["'{}'".format(d["id"].replace("'", "''")) for d in docs]
            str_ids = ", ".join(ids)
            str_filter = f"id IN ({str_ids})"
            table_instance.delete(str_filter)
            table_instance.insert(docs)
            self.logger.debug(f"INFINITY inserted into {table_name} {str_ids}.")
            return []
        finally:
            self.connPool.release_conn(inf_conn)

    def update(self, condition: dict, new_value: dict, index_name: str, knowledgebase_id: str) -> bool:
        from common.doc_store.availability import availability_parent_ids

        # if 'position_int' in newValue:
        #     logger.info(f"update position_int: {newValue['position_int']}")
        new_value = copy.deepcopy(new_value)
        inf_conn = self.connPool.get_conn()
        # Empty knowledgebase_id means use the index_name directly (metadata tables)
        table_name = index_name if not knowledgebase_id else f"{index_name}_{knowledgebase_id}"
        try:
            db_instance = inf_conn.get_database(self.dbName)
            table_instance = db_instance.get_table(table_name)
            # if "exists" in condition:
            #    del condition["exists"]

            clmns = {}
            if table_instance:
                for n, ty, de, _ in table_instance.show_columns().rows():
                    clmns[n] = (ty, de)
            filter = self.equivalent_condition_to_str(condition, table_instance)
            if condition and (not filter or filter == "1=1"):
                raise ValueError("Refusing an unconstrained Infinity update")
            if set(new_value) == {"available_int"} and "doc_id" in condition:
                status = int(new_value["available_int"])
                if "mom_id" in clmns:
                    counts = table_instance.output(["count(*)"]).filter(filter).to_result()[0]
                    count_values = list(counts.values())
                    if len(count_values) != 1 or len(count_values[0]) != 1:
                        raise ValueError("Unknown availability relationship count")
                    count = count_values[0][0]
                    data = table_instance.output(["id", "doc_id", "mom_id"]).filter(filter).to_result()[0]
                    if set(data) != {"id", "doc_id", "mom_id"} or any(len(values) != count for values in data.values()):
                        raise ValueError("Incomplete availability relationships")
                    rows: list[dict[str, Any]] = [dict(zip(data, values, strict=True)) for values in zip(*data.values(), strict=True)]
                    parents = availability_parent_ids(rows)
                    clauses = [self.equivalent_condition_to_str({"doc_id": doc_id, "id": ids}, table_instance) for doc_id, ids in parents.items() if ids]
                    if clauses:
                        parent = "(" + " OR ".join(f"({clause})" for clause in clauses) + ")"
                        table_instance.update(f"({filter}) AND {parent}", {"available_int": 0})
                        table_instance.update(f"({filter}) AND NOT {parent}", {"available_int": status})
                    else:
                        table_instance.update(filter, {"available_int": status})
                else:
                    table_instance.update(filter, {"available_int": status})
                return True
            removeValue = {}
            replacement = None
            if set(new_value) == {"remove", "add"} and isinstance(new_value["add"], dict) and "tag_kwd" in new_value["add"]:
                replacement = new_value.pop("add")["tag_kwd"]
                if not isinstance(replacement, str) or not replacement or "###" in replacement or new_value["remove"] != {"tag_kwd": condition.get("tag_kwd")}:
                    raise ValueError("Invalid tag replacement")
            for k, v in list(new_value.items()):
                if v is None and k not in {"extra", "meta_fields"}:
                    del new_value[k]
                elif k in COMPILATION_LIST_FIELDS:
                    new_value[k] = _write_compilation_list(k, v, clmns)
                elif k == "docnm_kwd":
                    new_value["docnm"] = self.list2str(v)
                elif k == "title_kwd":
                    if not new_value.get("docnm_kwd"):
                        new_value["docnm"] = self.list2str(v)
                elif k == "title_sm_tks":
                    if not new_value.get("docnm_kwd"):
                        new_value["docnm"] = v
                elif k == "important_kwd":
                    if isinstance(v, list):
                        empty_count = sum(1 for kw in v if kw == "")
                        tokens = [kw for kw in v if kw != ""]
                        new_value["important_keywords"] = self.list2str(tokens, ",")
                        new_value["important_kwd_empty_count"] = empty_count
                    else:
                        new_value["important_keywords"] = self.list2str(v, ",")
                elif k == "important_tks":
                    if not new_value.get("important_kwd"):
                        new_value["important_keywords"] = v
                elif k == "content_with_weight":
                    new_value["content"] = v
                elif k == "content_ltks":
                    if not new_value.get("content_with_weight"):
                        new_value["content"] = v
                elif k == "content_sm_ltks":
                    if not new_value.get("content_with_weight"):
                        new_value["content"] = v
                elif k == "authors_tks":
                    new_value["authors"] = v
                elif k == "authors_sm_tks":
                    if not new_value.get("authors_tks"):
                        new_value["authors"] = v
                elif k == "question_kwd":
                    new_value["questions"] = "\n".join(v)
                elif k == "question_tks":
                    if not new_value.get("question_kwd"):
                        new_value["questions"] = self.list2str(v)
                elif self.field_keyword(k):
                    if isinstance(v, list):
                        new_value[k] = "###".join(v)
                    else:
                        new_value[k] = v
                elif re.search(r"_feas$", k):
                    new_value[k] = json.dumps(v)
                elif k == "kb_id":
                    if isinstance(new_value[k], list):
                        new_value[k] = new_value[k][0]  # since d[k] is a list, but we need a str
                elif k == "position_int":
                    assert isinstance(v, list)
                    arr = [num for row in v for num in row]
                    new_value[k] = "_".join(f"{num:08x}" for num in arr)
                elif k in ["page_num_int", "top_int"]:
                    assert isinstance(v, list)
                    new_value[k] = "_".join(f"{num:08x}" for num in v)
                elif k == "extra":
                    new_value[k] = json.dumps(v) if isinstance(v, dict) else v if v else ""
                elif k == "meta_fields":
                    if isinstance(v, dict):
                        new_value[k] = json.dumps(v, ensure_ascii=False)
                    else:
                        new_value[k] = v if v else "{}"
                elif k == "remove":
                    if isinstance(v, str):
                        assert v in clmns, f"'{v}' should be in '{clmns}'."
                        ty, de = clmns[v]
                        if ty.lower().find("cha"):
                            if not de:
                                de = ""
                        new_value[v] = de
                        del new_value[k]
                    else:
                        for kk, vv in v.items():
                            removeValue[kk] = vv
                        del new_value[k]
                else:
                    new_value[k] = v
            for k in [
                "docnm_kwd",
                "title_tks",
                "title_sm_tks",
                "important_kwd",
                "important_tks",
                "content_with_weight",
                "content_ltks",
                "content_sm_ltks",
                "authors_tks",
                "authors_sm_tks",
                "question_kwd",
                "question_tks",
            ]:
                new_value.pop(k, None)

            # List and keyword clears are already encoded above. The SDK
            # cannot construct a constant from any other empty array, e.g.
            # a vector omitted by a partial read.
            for key, value in list(new_value.items()):
                if isinstance(value, list) and not value:
                    del new_value[key]

            remove_opt = {}  # "[k,new_value]": [id_to_update, ...]
            if removeValue:
                col_to_remove = list(removeValue.keys())
                row_to_opt = table_instance.output(col_to_remove + ["id"]).filter(filter).to_df()
                self.logger.debug(f"INFINITY search table {table_name!s}, filter {filter}, result: {row_to_opt[0]!s}")
                row_to_opt = self.get_fields(row_to_opt, col_to_remove)
                for id, old_v in row_to_opt.items():
                    for k, remove_v in removeValue.items():
                        if remove_v in old_v[k]:
                            new_v = [item for item in old_v[k] if item != remove_v]
                            if replacement is not None and replacement not in new_v:
                                new_v.append(replacement)
                            kv_key = json.dumps([k, new_v])
                            if kv_key not in remove_opt:
                                remove_opt[kv_key] = [id]
                            else:
                                remove_opt[kv_key].append(id)

            self.logger.debug(f"INFINITY update table {table_name}, filter {filter}, newValue {new_value}.")
            for update_kv, ids in remove_opt.items():
                k, v = json.loads(update_kv)
                id_filter = self.equivalent_condition_to_str({"id": ids}, table_instance)
                encoded = _write_compilation_list(k, v, clmns) if k in COMPILATION_LIST_FIELDS else "###".join(v)
                table_instance.update(f"({filter}) AND ({id_filter})", {k: encoded})

            if new_value:
                table_instance.update(filter, new_value)
            return True
        except InfinityException as exc:
            if exc.error_code != ErrorCode.TABLE_NOT_EXIST:
                raise
            self.logger.warning("INFINITY update skipped because table %s does not exist", table_name)
            return False
        finally:
            self.connPool.release_conn(inf_conn)

    def adjust_chunk_pagerank_fea(
        self,
        chunk_id: str,
        index_name: str,
        knowledgebase_id: str,
        delta: int,
        min_weight: int = 0,
        max_weight: int = 100,
        row_id: int | None = None,
        max_retries: int = 2,
    ) -> bool:
        # A reference's row_id can be stale after a rewrite. A numeric row
        # position alone may now identify an entirely different chunk.
        if not index_name or not knowledgebase_id or not chunk_id or not isinstance(delta, int):
            return False
        table_name = f"{index_name}_{knowledgebase_id}"
        safe_chunk_id = chunk_id.replace("'", "''")
        safe_kb_id = knowledgebase_id.replace("'", "''")
        scope = f"id = '{safe_chunk_id}' AND kb_id = '{safe_kb_id}'"
        lock = _PAGERANK_LOCKS[hash((table_name, chunk_id)) % len(_PAGERANK_LOCKS)]
        with lock:
            for attempt in range(max_retries + 1):
                inf_conn = self.connPool.get_conn()
                submitted = False
                try:
                    table = inf_conn.get_database(self.dbName).get_table(table_name)
                    rows = table.output([PAGERANK_FLD]).filter(scope).limit(2).to_result()[0][PAGERANK_FLD]
                    if len(rows) != 1:
                        return False
                    current = int(rows[0])
                    updated = max(min_weight, min(max_weight, current + delta))
                    if current == updated:
                        return True
                    # Match the original weight as well as the logical key.
                    # Never replay a submitted vote if its outcome is unknown.
                    submitted = True
                    table.update(f"{scope} AND {PAGERANK_FLD} = {current}", {PAGERANK_FLD: updated})
                    verified = table.output([PAGERANK_FLD]).filter(scope).limit(2).to_result()[0][PAGERANK_FLD]
                    return len(verified) == 1 and verified[0] == updated
                except InfinityException:
                    if submitted or attempt == max_retries:
                        self.logger.exception("Infinity feedback not confirmed for chunk %s", chunk_id)
                        return False
                finally:
                    self.connPool.release_conn(inf_conn)
        return False

    """
    Helper functions for search result
    """

    def get_fields(self, res: tuple[pd.DataFrame, int] | pd.DataFrame, fields: list[str]) -> dict[str, dict]:
        if isinstance(res, tuple):
            res = res[0]
        if not fields:
            return {}
        fields_all = fields.copy()
        fields_all.append("id")
        fields_all = set(fields_all)
        if "docnm" in res.columns:
            for field in ["docnm_kwd", "title_tks", "title_sm_tks"]:
                if field in fields_all:
                    res[field] = res["docnm"]
        if "important_keywords" in res.columns:
            if "important_kwd" in fields_all:
                if "important_kwd_empty_count" in res.columns:
                    base = res["important_keywords"].apply(lambda raw: raw.split(",") if raw else [])
                    counts = res["important_kwd_empty_count"].fillna(0).astype(int)
                    res["important_kwd"] = [tokens + [""] * empty_count for tokens, empty_count in zip(base.tolist(), counts.tolist())]
                else:
                    res["important_kwd"] = res["important_keywords"].apply(lambda v: v.split(",") if v else [])
            if "important_tks" in fields_all:
                res["important_tks"] = res["important_keywords"]
        if "questions" in res.columns:
            if "question_kwd" in fields_all:
                res["question_kwd"] = res["questions"].apply(lambda v: v.splitlines())
            if "question_tks" in fields_all:
                res["question_tks"] = res["questions"]
        if "content" in res.columns:
            for field in ["content_with_weight", "content_ltks", "content_sm_ltks"]:
                if field in fields_all:
                    res[field] = res["content"]
        if "authors" in res.columns:
            for field in ["authors_tks", "authors_sm_tks"]:
                if field in fields_all:
                    res[field] = res["authors"]

        column_map = {col.lower(): col for col in res.columns}
        # Infinity returns row_id() as row_id; keep lookup compatible with requested fields.
        if "row_id()" in fields_all and "row_id" in column_map:
            column_map["row_id()"] = column_map["row_id"]
        matched_columns = {column_map[col.lower()]: col for col in fields_all if col.lower() in column_map}
        none_columns = [col for col in fields_all if col.lower() not in column_map]

        res2 = res[matched_columns.keys()]
        res2 = res2.rename(columns=matched_columns)
        res2.drop_duplicates(subset=["id"], inplace=True)

        for column in list(res2.columns):
            k = column.lower()
            if k in COMPILATION_LIST_FIELDS:
                res2[column] = res2[column].apply(_read_compilation_list)
            elif self.field_keyword(k):
                res2[column] = res2[column].apply(lambda v: [kwd for kwd in v.split("###") if kwd])
            elif re.search(r"_feas$", k):
                res2[column] = res2[column].apply(lambda v: json.loads(v) if v else {})
            elif k == "chunk_data":
                res2[column] = res2[column].apply(lambda v: json.loads(v) if v and isinstance(v, str) else v)
            elif k == "position_int":

                def to_position_int(v):
                    if v:
                        arr = [int(hex_val, 16) for hex_val in v.split("_")]
                        v = [arr[i : i + 5] for i in range(0, len(arr), 5)]
                    else:
                        v = []
                    return v

                res2[column] = res2[column].apply(to_position_int)
            elif k in ["page_num_int", "top_int"]:
                res2[column] = res2[column].apply(lambda v: [int(hex_val, 16) for hex_val in v.split("_")] if v else [])
            else:
                pass
        for column in ["docnm", "important_keywords", "questions", "content", "authors"]:
            if column in res2:
                del res2[column]
        for column in none_columns:
            res2[column] = None

        return res2.set_index("id").to_dict(orient="index")
