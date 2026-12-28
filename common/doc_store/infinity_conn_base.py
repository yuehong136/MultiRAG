#
#  Copyright 2025 The MultiRAG Authors. All Rights Reserved.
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

import json
import logging
import os
import re
import time
from abc import abstractmethod
from functools import partial
from typing import Any

import infinity
import pandas as pd
from infinity.common import ConflictType
from infinity.errors import ErrorCode
from infinity.index import IndexInfo, IndexType

from common import settings
from common.doc_store.doc_store_base import DocStoreConnection, MatchExpr, OrderByExpr
from common.doc_store.infinity_metadata import _retry_on_meta_contention
from common.doc_store.infinity_pool import InfinityPoolTimeout
from common.file_utils import get_project_base_directory
from core.nlp import is_english

COMPILATION_LIST_FIELDS = frozenset(
    {
        "source_chunk_ids",
        "source_doc_ids",
        "compilation_template_ids",
        "doc_ids_kwd",
        "entity_names_kwd",
        "outlinks_kwd",
        "related_kb_pages_kwd",
        "rechunked_from_chunk_ids",
    }
)


def _compilation_filter(field: str, value: Any, column_type: str) -> str:
    """Match whole elements, including on old ###-joined varchar columns."""
    items = value if isinstance(value, list | tuple) else [value]
    clauses = []
    for item in items:
        if not isinstance(item, str) or not item:
            raise ValueError(f"Expected a nonempty string for {field}")
        if column_type.lower() == "json":
            literal = json.dumps(item, ensure_ascii=False).replace("'", "''")
            clauses.append(f"json_contains({field}, '{literal}')")
        elif column_type.lower() == "varchar":
            if "###" in item:
                raise ValueError(f"Ambiguous legacy separator in {field}")
            literal = item.replace("'", "''")
            pattern = literal.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            clauses.append(f"{field}='{literal}'")
            for token in (f"{pattern}###%", f"%###{pattern}###%", f"%###{pattern}"):
                clauses.append(f"{field} LIKE '{token}' ESCAPE '!'")
        else:
            raise ValueError(f"Unknown compilation column {field}")
    return "(" + " OR ".join(clauses) + ")" if clauses else "1=0"


class InfinityConnectionBase(DocStoreConnection):
    def __init__(self, mapping_file_name: str = "infinity_mapping.json", logger_name: str = "multirag.infinity_conn", table_name_prefix: str = "multirag_") -> None:
        from common.doc_store.infinity_conn_pool import INFINITY_CONN

        self.dbName = settings.INFINITY.get("db_name", "default_db")
        self.mapping_file_name = mapping_file_name
        self.logger = logging.getLogger(logger_name)
        self.table_name_prefix = table_name_prefix
        infinity_uri = settings.INFINITY["uri"]
        if ":" in infinity_uri:
            host, port = infinity_uri.split(":")
            infinity_uri = infinity.common.NetworkAddress(host, int(port))
        self.logger.info(f"Use Infinity {infinity_uri} as the doc engine.")
        conn_pool = INFINITY_CONN.get_conn_pool()
        for _ in range(24):
            try:
                inf_conn = conn_pool.get_conn()
                try:
                    res = inf_conn.show_current_node()
                finally:
                    conn_pool.release_conn(inf_conn)
                if res.error_code == ErrorCode.OK and res.server_status in ["started", "alive"]:
                    break
                self.logger.warning(f"Infinity status: {res.server_status}. Waiting Infinity {infinity_uri} to be healthy.")
                time.sleep(5)
            except InfinityPoolTimeout:
                raise
            except Exception as e:
                conn_pool = INFINITY_CONN.refresh_conn_pool()
                self.logger.warning(f"{e!s}. Waiting Infinity {infinity_uri} to be healthy.")
                time.sleep(5)
        else:
            msg = f"Infinity {infinity_uri} is unhealthy in 120s."
            self.logger.error(msg)
            raise Exception(msg)
        # Migration includes add_columns, which is not safe to replay as a
        # batch. Only individual Ignore CREATE calls have contention retries.
        inf_conn = conn_pool.get_conn()
        try:
            self._migrate_db(inf_conn)
        finally:
            conn_pool.release_conn(inf_conn)
        self.connPool = conn_pool
        self.logger.info(f"Infinity {infinity_uri} is healthy.")

    def _migrate_db(self, inf_conn: Any) -> None:
        inf_db = _retry_on_meta_contention("create_database", partial(inf_conn.create_database, self.dbName, ConflictType.Ignore), logger=self.logger)
        fp_mapping = os.path.join(get_project_base_directory(), "configs", self.mapping_file_name)
        if not os.path.exists(fp_mapping):
            raise Exception(f"Mapping file not found at {fp_mapping}")
        with open(fp_mapping) as f:
            schema = json.load(f)
        table_names = inf_db.list_tables().table_names
        for table_name in table_names:
            if not table_name.startswith(self.table_name_prefix):
                # Skip tables not created by me
                continue
            inf_table = inf_db.get_table(table_name)
            index_names = inf_table.list_indexes().index_names
            if "q_vec_idx" not in index_names:
                # Skip tables not created by me
                continue
            table_columns = inf_table.show_columns()
            column_names = set(table_columns["name"])
            for field_name, field_info in schema.items():
                is_new_column = field_name not in column_names
                if not is_new_column and field_name in COMPILATION_LIST_FIELDS:
                    # Existing varchar tables keep their original encoding and indexes.
                    if dict(zip(table_columns["name"], table_columns["type"], strict=True))[field_name].lower() != "json":
                        continue
                if is_new_column:
                    res = inf_table.add_columns({field_name: field_info})
                    assert res.error_code == infinity.ErrorCode.OK
                    self.logger.info(f"INFINITY added following column to table {table_name}: {field_name} {field_info}")

                if field_info["type"] == "varchar" and "analyzer" in field_info:
                    analyzers = field_info["analyzer"]
                    if isinstance(analyzers, str):
                        analyzers = [analyzers]
                    for analyzer in analyzers:
                        _retry_on_meta_contention(
                            "create_index",
                            partial(
                                inf_table.create_index,
                                f"ft_{re.sub(r'[^a-zA-Z0-9]', '_', field_name)}_{re.sub(r'[^a-zA-Z0-9]', '_', analyzer)}",
                                IndexInfo(field_name, IndexType.FullText, {"ANALYZER": analyzer}),
                                ConflictType.Ignore,
                            ),
                            logger=self.logger,
                        )

                if "index_type" in field_info:
                    index_config = field_info["index_type"]
                    if isinstance(index_config, str) and index_config == "secondary":
                        _retry_on_meta_contention(
                            "create_index",
                            partial(
                                inf_table.create_index,
                                f"sec_{field_name}",
                                IndexInfo(field_name, IndexType.Secondary),
                                ConflictType.Ignore,
                            ),
                            logger=self.logger,
                        )
                        self.logger.info(f"INFINITY created secondary index sec_{field_name} for field {field_name}")
                    elif isinstance(index_config, dict):
                        if index_config.get("type") == "secondary":
                            params = {}
                            if "cardinality" in index_config:
                                params = {"cardinality": index_config["cardinality"]}
                            _retry_on_meta_contention(
                                "create_index",
                                partial(
                                    inf_table.create_index,
                                    f"sec_{field_name}",
                                    IndexInfo(field_name, IndexType.Secondary, params),
                                    ConflictType.Ignore,
                                ),
                                logger=self.logger,
                            )
                            self.logger.info(f"INFINITY created secondary index sec_{field_name} for field {field_name} with params {params}")

    """
    Dataframe and fields convert
    """

    @staticmethod
    @abstractmethod
    def field_keyword(field_name: str):
        # judge keyword or not, such as "*_kwd" tag-like columns.
        raise NotImplementedError("Not implemented")

    @abstractmethod
    def convert_select_fields(self, output_fields: list[str]) -> list[str]:
        # rm _kwd, _tks, _sm_tks, _with_weight suffix in field name.
        raise NotImplementedError("Not implemented")

    @staticmethod
    @abstractmethod
    def convert_matching_field(field_weight_str: str) -> str:
        # convert matching field to
        raise NotImplementedError("Not implemented")

    @staticmethod
    def list2str(lst: str | list, sep: str = " ") -> str:
        if isinstance(lst, str):
            return lst
        return sep.join(lst)

    def equivalent_condition_to_str(self, condition: dict[Any, Any], table_instance: Any = None, *, read_legacy_chunks: bool = False, columns: dict[str, tuple[str, Any]] | None = None) -> str | None:
        assert "_id" not in condition
        if columns is None:
            columns = {n: (ty, de) for n, ty, de, _ in table_instance.show_columns().rows()} if table_instance else {}

        def exists(cln: str) -> str:
            nonlocal columns
            assert cln in columns, f"'{cln}' should be in '{columns}'."
            ty, de = columns[cln]
            if ty.lower().find("cha"):
                if not de:
                    de = ""
                return f" {cln}!='{de}' "
            return f"{cln}!={de}"

        cond = []
        for k, v in condition.items():
            if not isinstance(k, str):
                continue
            if k in COMPILATION_LIST_FIELDS:
                cond.append(_compilation_filter(k, v, columns.get(k, ("", None))[0]))
                continue
            if k in {"compile_kwd", "type_kwd", "parent_kwd", "scope_kwd"}:
                # Navigation names are identities. A token match on "root"
                # must not select children of "root-1" during a move.
                exact = []
                for item in v if isinstance(v, list | tuple) else [v]:
                    if not isinstance(item, str) or not item.strip():
                        raise ValueError(f"Expected a nonempty string for {k}")
                    literal = item.replace("'", "''")
                    exact.append(f"{k}='{literal}'")
                cond.append("(" + " OR ".join(exact) + ")" if exact else "1=0")
                continue
            if k == "available_int" and v == 0:
                cond.append("available_int=0")
                continue
            if not v:
                continue
            if self.field_keyword(k):
                if isinstance(v, list):
                    inCond = []
                    for item in v:
                        if isinstance(item, str):
                            item = item.replace("'", "''")
                        inCond.append(f"filter_fulltext('{self.convert_matching_field(k)}', '{item}')")
                    if inCond:
                        strInCond = " or ".join(inCond)
                        strInCond = f"({strInCond})"
                        cond.append(strInCond)
                else:
                    escaped_v = str(v).replace("'", "''")
                    cond.append(f"filter_fulltext('{self.convert_matching_field(k)}', '{escaped_v}')")
            elif isinstance(v, list):
                inCond = []
                for item in v:
                    if isinstance(item, str):
                        item = item.replace("'", "''")
                        inCond.append(f"'{item}'")
                    else:
                        inCond.append(str(item))
                if inCond:
                    strInCond = ", ".join(inCond)
                    strInCond = f"{k} IN ({strInCond})"
                    cond.append(strInCond)
            elif k == "must_not":
                # Only document-list reads may inspect a pre-compilation
                # table. Never discard a mutation or a positive predicate.
                if read_legacy_chunks and v == {"exists": "compile_kwd"} and "compile_kwd" not in columns and {"doc_id", "kb_id", "id"} <= columns.keys():
                    continue
                if isinstance(v, dict):
                    for kk, vv in v.items():
                        if kk == "exists":
                            cond.append("NOT (%s)" % exists(vv))
            elif isinstance(v, str):
                escaped_v = v.replace("'", "''")
                cond.append(f"{k}='{escaped_v}'")
            elif k == "exists":
                cond.append(exists(v))
            else:
                cond.append(f"{k}={v!s}")
        return " AND ".join(cond) if cond else "1=1"

    @staticmethod
    def concat_dataframes(df_list: list[pd.DataFrame], select_fields: list[str]) -> pd.DataFrame:
        df_list2 = [df for df in df_list if not df.empty]
        if df_list2:
            return pd.concat(df_list2, axis=0).reset_index(drop=True)

        schema = []
        for field_name in select_fields:
            if field_name == "score()":  # Workaround: fix schema is changed to score()
                schema.append("SCORE")
            elif field_name == "similarity()":  # Workaround: fix schema is changed to similarity()
                schema.append("SIMILARITY")
            elif field_name == "row_id()":  # Workaround: Infinity returns "row_id" not "row_id()"
                schema.append("row_id")
            else:
                schema.append(field_name)
        return pd.DataFrame(columns=schema)

    """
    Database operations
    """

    def db_type(self) -> str:
        return "infinity"

    def health(self) -> dict:
        """
        Return the health status of the database.
        """
        inf_conn = self.connPool.get_conn()
        try:
            res = inf_conn.show_current_node()
            res2 = {
                "type": "infinity",
                "status": "green" if res.error_code == 0 and res.server_status in ["started", "alive"] else "red",
                "error": res.error_msg,
            }
            return res2
        finally:
            self.connPool.release_conn(inf_conn)

    """
    Table operations
    """

    def create_idx(self, index_name: str, dataset_id: str, vector_size: int, parser_id: str | None = None) -> bool:
        inf_conn = self.connPool.get_conn()
        try:
            return self._create_idx(inf_conn, index_name, dataset_id, vector_size, parser_id)
        finally:
            self.connPool.release_conn(inf_conn)

    def _create_idx(self, inf_conn: Any, index_name: str, dataset_id: str, vector_size: int, parser_id: str | None = None) -> bool:
        """Create a table using the caller's session, including first-write provisioning."""
        table_name = f"{index_name}_{dataset_id}"
        self.logger.debug(f"CREATE_IDX: Creating table {table_name}, parser_id: {parser_id}")

        inf_db = _retry_on_meta_contention("create_database", partial(inf_conn.create_database, self.dbName, ConflictType.Ignore), logger=self.logger)

        # Use configured schema
        fp_mapping = os.path.join(get_project_base_directory(), "configs", self.mapping_file_name)
        if not os.path.exists(fp_mapping):
            raise Exception(f"Mapping file not found at {fp_mapping}")
        with open(fp_mapping) as f:
            schema = json.load(f)

        if parser_id is not None:
            from common.constants import ParserType

            if parser_id == ParserType.TABLE.value:
                schema["chunk_data"] = {"type": "json", "default": "{}"}
                self.logger.info("Added chunk_data column for TABLE parser")

        vector_name = f"q_{vector_size}_vec"
        schema[vector_name] = {"type": f"vector,{vector_size},float"}
        inf_table = _retry_on_meta_contention(
            "create_table",
            partial(
                inf_db.create_table,
                table_name,
                schema,
                ConflictType.Ignore,
            ),
            logger=self.logger,
        )
        _retry_on_meta_contention(
            "create_index",
            partial(
                inf_table.create_index,
                "q_vec_idx",
                IndexInfo(
                    vector_name,
                    IndexType.Hnsw,
                    {
                        "M": "16",
                        "ef_construction": "50",
                        "metric": "cosine",
                        "encode": "lvq",
                    },
                ),
                ConflictType.Ignore,
            ),
            logger=self.logger,
        )
        for field_name, field_info in schema.items():
            if field_info["type"] != "varchar" or "analyzer" not in field_info:
                continue
            analyzers = field_info["analyzer"]
            if isinstance(analyzers, str):
                analyzers = [analyzers]
            for analyzer in analyzers:
                _retry_on_meta_contention(
                    "create_index",
                    partial(
                        inf_table.create_index,
                        f"ft_{re.sub(r'[^a-zA-Z0-9]', '_', field_name)}_{re.sub(r'[^a-zA-Z0-9]', '_', analyzer)}",
                        IndexInfo(field_name, IndexType.FullText, {"ANALYZER": analyzer}),
                        ConflictType.Ignore,
                    ),
                    logger=self.logger,
                )

        # Create secondary indexes for fields with index_type
        for field_name, field_info in schema.items():
            if "index_type" not in field_info:
                continue
            index_config = field_info["index_type"]
            if isinstance(index_config, str) and index_config == "secondary":
                _retry_on_meta_contention(
                    "create_index",
                    partial(
                        inf_table.create_index,
                        f"sec_{field_name}",
                        IndexInfo(field_name, IndexType.Secondary),
                        ConflictType.Ignore,
                    ),
                    logger=self.logger,
                )
                self.logger.info(f"INFINITY created secondary index sec_{field_name} for field {field_name}")
            elif isinstance(index_config, dict):
                if index_config.get("type") == "secondary":
                    params = {}
                    if "cardinality" in index_config:
                        params = {"cardinality": index_config["cardinality"]}
                    _retry_on_meta_contention(
                        "create_index",
                        partial(
                            inf_table.create_index,
                            f"sec_{field_name}",
                            IndexInfo(field_name, IndexType.Secondary, params),
                            ConflictType.Ignore,
                        ),
                        logger=self.logger,
                    )
                    self.logger.info(f"INFINITY created secondary index sec_{field_name} for field {field_name} with params {params}")

        self.logger.info(f"INFINITY created table {table_name}, vector size {vector_size}")
        return True

    def create_doc_meta_idx(self, index_name: str) -> bool:
        """Create a per-tenant document metadata table (no dataset_id suffix)."""
        inf_conn = self.connPool.get_conn()
        try:
            inf_db = _retry_on_meta_contention("create_database", partial(inf_conn.create_database, self.dbName, ConflictType.Ignore), logger=self.logger)
            fp_mapping = os.path.join(get_project_base_directory(), "configs", "doc_meta_infinity_mapping.json")
            if not os.path.exists(fp_mapping):
                self.logger.error(f"Document metadata mapping file not found at {fp_mapping}")
                return False
            with open(fp_mapping) as f:
                schema = json.load(f)
            _retry_on_meta_contention("create_table", partial(inf_db.create_table, index_name, schema, ConflictType.Ignore), logger=self.logger)
            inf_table = inf_db.get_table(index_name)
            _retry_on_meta_contention(
                "create_index",
                partial(
                    inf_table.create_index,
                    f"idx_{index_name}_id",
                    IndexInfo("id", IndexType.Secondary),
                    ConflictType.Ignore,
                ),
                logger=self.logger,
            )
            _retry_on_meta_contention(
                "create_index",
                partial(
                    inf_table.create_index,
                    f"idx_{index_name}_kb_id",
                    IndexInfo("kb_id", IndexType.Secondary),
                    ConflictType.Ignore,
                ),
                logger=self.logger,
            )
            self.logger.info(f"INFINITY created metadata table {index_name}")
            return True
        except Exception as e:
            self.logger.exception(f"Error creating metadata table {index_name}: {e}")
            return False
        finally:
            self.connPool.release_conn(inf_conn)

    def delete_idx(self, index_name: str, dataset_id: str) -> None:
        # Empty dataset_id means delete the table directly (used for metadata tables)
        table_name = index_name if not dataset_id else f"{index_name}_{dataset_id}"
        inf_conn = self.connPool.get_conn()
        try:
            db_instance = inf_conn.get_database(self.dbName)
            _retry_on_meta_contention("drop_table", partial(db_instance.drop_table, table_name, ConflictType.Ignore), logger=self.logger)
            self.logger.info(f"INFINITY dropped table {table_name}")
        finally:
            self.connPool.release_conn(inf_conn)

    def index_exist(self, index_name: str, dataset_id: str) -> bool:
        # Empty dataset_id means check the table name directly (used for metadata tables)
        table_name = index_name if not dataset_id else f"{index_name}_{dataset_id}"
        inf_conn = self.connPool.get_conn()
        try:
            db_instance = inf_conn.get_database(self.dbName)
            _ = db_instance.get_table(table_name)
            return True
        except Exception as e:
            self.logger.warning(f"INFINITY indexExist {e!s}")
            return False
        finally:
            self.connPool.release_conn(inf_conn)

    """
    CRUD operations
    """

    @abstractmethod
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
        dataset_ids: list[str],
        agg_fields: list[str] | None = None,
        rank_feature: dict | None = None,
    ) -> tuple[pd.DataFrame, int]:
        raise NotImplementedError("Not implemented")

    @abstractmethod
    def get(self, doc_id: str, index_name: str, knowledgebase_ids: list[str]) -> dict | None:
        raise NotImplementedError("Not implemented")

    @abstractmethod
    def insert(self, documents: list[dict], index_name: str, dataset_ids: str = None) -> list[str]:
        raise NotImplementedError("Not implemented")

    @abstractmethod
    def update(self, condition: dict, new_value: dict, index_name: str, dataset_id: str) -> bool:
        raise NotImplementedError("Not implemented")

    def delete(self, condition: dict, index_name: str, dataset_id: str) -> int:
        inf_conn = self.connPool.get_conn()
        try:
            db_instance = inf_conn.get_database(self.dbName)
            # Empty dataset_id means use the index_name directly (metadata tables)
            table_name = index_name if not dataset_id else f"{index_name}_{dataset_id}"
            try:
                table_instance = db_instance.get_table(table_name)
            except Exception:
                self.logger.warning(f"Skipped deleting from table {table_name} since the table doesn't exist.")
                return 0
            filter = self.equivalent_condition_to_str(condition, table_instance)
            if condition and (not filter or filter == "1=1"):
                raise ValueError("Refusing an unconstrained Infinity delete")
            self.logger.debug(f"INFINITY delete table {table_name}, filter {filter}.")
            res = table_instance.delete(filter)
            return res.deleted_rows
        finally:
            self.connPool.release_conn(inf_conn)

    """
    Helper functions for search result
    """

    def get_total(self, res: tuple[pd.DataFrame, int] | pd.DataFrame) -> int:
        if isinstance(res, tuple):
            return res[1]
        return len(res)

    def get_doc_ids(self, res: tuple[pd.DataFrame, int] | pd.DataFrame) -> list[str]:
        if isinstance(res, tuple):
            df, count = res
            if count == 0:
                return []
        else:
            df = res
        if df.empty or "id" not in df.columns:
            return []
        return list(df["id"])

    @abstractmethod
    def get_fields(self, res: tuple[pd.DataFrame, int] | pd.DataFrame, fields: list[str]) -> dict[str, dict]:
        raise NotImplementedError("Not implemented")

    def get_highlight(
        self,
        res: tuple[pd.DataFrame, int] | pd.DataFrame,
        keywords: list[str],
        field_name: str,
    ) -> dict[str, str]:
        if isinstance(res, tuple):
            df, _ = res
        else:
            df = res
        if df.empty or "id" not in df.columns:
            return {}
        if field_name not in df.columns:
            if field_name == "content_with_weight" and "content" in df.columns:
                field_name = "content"
            else:
                return {}

        ans = {}
        num_rows = len(df)
        column_id = df["id"]
        for i in range(num_rows):
            doc_id = column_id[i]
            txt = df[field_name][i]
            if re.search(r"<em>[^<>]+</em>", txt, flags=re.IGNORECASE | re.MULTILINE):
                ans[doc_id] = txt
                continue
            txt = re.sub(r"[\r\n]", " ", txt, flags=re.IGNORECASE | re.MULTILINE)
            txt_list = []
            for t in re.split(r"[.?!;\n]", txt):
                if is_english([t]):
                    for w in keywords:
                        t = re.sub(
                            r"(^|[ .?/'\"\(\)!,:;-])(%s)([ .?/'\"\(\)!,:;-])" % re.escape(w),
                            r"\1<em>\2</em>\3",
                            t,
                            flags=re.IGNORECASE | re.MULTILINE,
                        )
                else:
                    for w in sorted(keywords, key=len, reverse=True):
                        t = re.sub(
                            re.escape(w),
                            f"<em>{w}</em>",
                            t,
                            flags=re.IGNORECASE | re.MULTILINE,
                        )
                if not re.search(r"<em>[^<>]+</em>", t, flags=re.IGNORECASE | re.MULTILINE):
                    continue
                txt_list.append(t)
            if txt_list:
                ans[doc_id] = "...".join(txt_list)
            else:
                ans[doc_id] = txt
        return ans

    def get_aggregation(self, res: tuple[pd.DataFrame, int] | pd.DataFrame, field_name: str):
        """
        Manual aggregation for tag fields since Infinity doesn't provide native aggregation
        """
        from collections import Counter

        # Extract DataFrame from result
        if isinstance(res, tuple):
            df, _ = res
        else:
            df = res

        if df.empty or field_name not in df.columns:
            return []

        # Aggregate tag counts
        tag_counter = Counter()

        for value in df[field_name]:
            if pd.isna(value) or not value:
                continue

            # Handle different tag formats
            if isinstance(value, str):
                # Split by ### for tag_kwd field or comma for other formats
                if field_name == "tag_kwd" and "###" in value:
                    tags = [tag.strip() for tag in value.split("###") if tag.strip()]
                else:
                    # Try comma separation as fallback
                    tags = [tag.strip() for tag in value.split(",") if tag.strip()]

                for tag in tags:
                    if tag:  # Only count non-empty tags
                        tag_counter[tag] += 1
            elif isinstance(value, list):
                # Handle list format
                for tag in value:
                    if tag and isinstance(tag, str):
                        tag_counter[tag.strip()] += 1

        # Return as list of [tag, count] pairs, sorted by count descending
        return [[tag, count] for tag, count in tag_counter.most_common()]

    """
    SQL
    """

    def sql(self, sql: str, fetch_size: int, format: str):
        """
        Execute SQL query on Infinity database via psql command.
        Transform text-to-sql for Infinity's SQL syntax.
        """
        import subprocess

        try:
            self.logger.debug(f"InfinityConnection.sql get sql: {sql}")

            # Clean up SQL
            sql = re.sub(r"[ `]+", " ", sql)
            sql = sql.replace("%", "")

            # Transform SELECT field aliases to actual stored field names
            # Build field mapping from infinity_mapping.json comment field
            field_mapping = {}
            # Also build reverse mapping for column names in result
            reverse_mapping = {}
            fp_mapping = os.path.join(get_project_base_directory(), "configs", self.mapping_file_name)
            if os.path.exists(fp_mapping):
                with open(fp_mapping) as f:
                    schema = json.load(f)
                for field_name, field_info in schema.items():
                    if "comment" in field_info:
                        # Parse comma-separated aliases from comment
                        # e.g., "docnm_kwd, title_tks, title_sm_tks"
                        aliases = [a.strip() for a in field_info["comment"].split(",")]
                        for alias in aliases:
                            field_mapping[alias] = field_name
                            reverse_mapping[field_name] = alias  # Store first alias for reverse mapping

            # Replace field names in SELECT clause
            select_match = re.search(r"(select\s+.*?)(from\s+)", sql, re.IGNORECASE)
            if select_match:
                select_clause = select_match.group(1)
                from_clause = select_match.group(2)

                # Apply field transformations
                for alias, actual in field_mapping.items():
                    select_clause = re.sub(rf"(^|[, ]){alias}([, ]|$)", rf"\1{actual}\2", select_clause)

                sql = select_clause + from_clause + sql[select_match.end() :]

            # Also replace field names in WHERE, ORDER BY, GROUP BY, and HAVING clauses
            for alias, actual in field_mapping.items():
                # Transform in WHERE clause
                sql = re.sub(rf"(\bwhere\s+[^;]*?)(\b){re.escape(alias)}\b", rf"\1{actual}", sql, flags=re.IGNORECASE)
                # Transform in ORDER BY clause
                sql = re.sub(rf"(\border by\s+[^;]*?)(\b){re.escape(alias)}\b", rf"\1{actual}", sql, flags=re.IGNORECASE)
                # Transform in GROUP BY clause
                sql = re.sub(rf"(\bgroup by\s+[^;]*?)(\b){re.escape(alias)}\b", rf"\1{actual}", sql, flags=re.IGNORECASE)
                # Transform in HAVING clause
                sql = re.sub(rf"(\bhaving\s+[^;]*?)(\b){re.escape(alias)}\b", rf"\1{actual}", sql, flags=re.IGNORECASE)

            self.logger.debug(f"InfinityConnection.sql to execute: {sql}")

            # Get connection parameters from the Infinity connection pool wrapper
            # We need to use INFINITY_CONN singleton, not the raw ConnectionPool
            from common.doc_store.infinity_conn_pool import INFINITY_CONN

            conn_info = INFINITY_CONN.get_conn_uri()

            # Parse host and port from conn_info
            if conn_info and "host=" in conn_info:
                host_match = re.search(r"host=(\S+)", conn_info)
                if host_match:
                    host = host_match.group(1)
                else:
                    host = "infinity"
            else:
                host = "infinity"

            # Parse port from conn_info, default to 5432 if not found
            if conn_info and "port=" in conn_info:
                port_match = re.search(r"port=(\d+)", conn_info)
                if port_match:
                    port = port_match.group(1)
                else:
                    port = "5432"
            else:
                port = "5432"

            # Use psql command to execute SQL
            # Use full path to psql to avoid PATH issues
            psql_path = "/usr/bin/psql"
            # Check if psql exists at expected location, otherwise try to find it
            import shutil

            psql_from_path = shutil.which("psql")
            if psql_from_path:
                psql_path = psql_from_path

            # Execute SQL with psql to get both column names and data in one call
            psql_cmd = [
                psql_path,
                "-h",
                host,
                "-p",
                port,
                "-c",
                sql,
            ]

            self.logger.debug(f"Executing psql command: {' '.join(psql_cmd)}")

            result = subprocess.run(
                psql_cmd,
                capture_output=True,
                text=True,
                timeout=10,  # 10 second timeout
            )

            if result.returncode != 0:
                error_msg = result.stderr.strip()
                raise Exception(f"psql command failed: {error_msg}\nSQL: {sql}")

            # Parse the output
            output = result.stdout.strip()
            if not output:
                # No results
                return {"columns": [], "rows": []} if format == "json" else []

            # Parse psql table output which has format:
            #  col1 | col2 | col3
            #  -----+-----+-----
            #  val1 | val2 | val3
            lines = output.split("\n")

            # Extract column names from first line
            columns = []
            rows = []

            if len(lines) >= 1:
                header_line = lines[0]
                for col_name in header_line.split("|"):
                    col_name = col_name.strip()
                    if col_name:
                        columns.append({"name": col_name})

            # Data starts after the separator line (line with dashes)
            data_start = 2 if len(lines) >= 2 and "-" in lines[1] else 1
            for i in range(data_start, len(lines)):
                line = lines[i].strip()
                # Skip empty lines and footer lines like "(1 row)"
                if not line or re.match(r"^\(\d+ row", line):
                    continue
                # Split by | and strip each cell
                row = [cell.strip() for cell in line.split("|")]
                # Ensure row matches column count
                if len(row) == len(columns):
                    rows.append(row)
                elif len(row) > len(columns):
                    # Row has more cells than columns - truncate
                    rows.append(row[: len(columns)])
                elif len(row) < len(columns):
                    # Row has fewer cells - pad with empty strings
                    rows.append(row + [""] * (len(columns) - len(row)))

            if format == "json":
                result = {"columns": columns, "rows": rows[:fetch_size] if fetch_size > 0 else rows}
            else:
                result = rows[:fetch_size] if fetch_size > 0 else rows

            return result

        except subprocess.TimeoutExpired:
            self.logger.exception(f"InfinityConnection.sql timeout. SQL:\n{sql}")
            raise Exception(f"SQL timeout\n\nSQL: {sql}")
        except Exception as e:
            self.logger.exception(f"InfinityConnection.sql got exception. SQL:\n{sql}")
            raise Exception(f"SQL error: {e}\n\nSQL: {sql}")
