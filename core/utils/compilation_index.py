"""Versioned compilation rows in the dataset's own dense and text index.

A SQL manifest publishes immutable Milvus primary keys. Readers never search
uncommitted generations, including a new draft with an identical logical ID.
"""

from __future__ import annotations

import json
import math
import re
from itertools import batched
from typing import Any
from uuid import uuid4

from pymilvus import DataType

from common import settings
from core.nlp import search

Row = dict[str, Any]
_MANIFEST = frozenset(
    {
        "id",
        "doc_id",
        "kb_id",
        "scope_kwd",
        "compile_kwd",
        "type_kwd",
        "doc_ids_kwd",
        "slug_kwd",
        "title_kwd",
        "page_type_kwd",
        "topic_kwd",
        "outlinks_int",
        "template_order",
        "template_name",
        "entity_names_kwd",
        "page_index_ordered",
        "compilation_template_ids",
        "compilation_template_kind_kwd",
        "knowledge_graph_kwd",
        "name_kwd",
        "mention_count_int",
        "from_entity_kwd",
        "to_entity_kwd",
        "skill_kwd",
        "input_signature",
    }
)
# Wiki provenance is mutable under the dataset lock; immutable Milvus
# bodies remain readable while the SQL manifest relinquishes one source.
_WIKI_SOURCES = ("source_doc_ids", "source_chunk_ids", "input_signature")
_FIELDS = {"scope_kwd": 16, "compile_kwd": 128, "compile_tenant": 128, "compile_payload": 65535, "parent_kwd": 128}
_VECTOR = re.compile(r"q_(\d+)_vec")


def _vector(values: Any, dim: int) -> list[float]:
    vector = [float(n) for n in values]
    if len(vector) != dim or not all(math.isfinite(n) for n in vector) or not any(vector):
        raise ValueError("Invalid compilation embedding")
    return vector


class CompilationIndex:
    def __init__(self, tenant_id: str, kb_id: str, kb_name: str | None) -> None:
        if not tenant_id or not kb_id:
            raise ValueError("Missing compilation scope")
        self.tenant_id = tenant_id
        self.kb_id = kb_id
        self.collection = search.index_name_one(tenant_id, kb_name) if kb_name else search.index_name(tenant_id)[0]
        self.store = settings.docStoreConn
        self.native = self.store.db_type() == "milvus"
        self._fields: dict[str, Row] = {}

    def _schema(self) -> dict[str, Row]:
        if not self._fields:
            client = self.store.get_client()

            def describe() -> dict[str, Row]:
                return {f["name"]: f for f in client.describe_collection(self.collection)["fields"]}

            fields = describe()
            # DDL is additive only. Recheck concurrent schema upgrades and
            # never rewrite a source vector or drop the collection.
            for name, length in _FIELDS.items():
                if name not in fields:
                    try:
                        client.add_collection_field(self.collection, name, DataType.VARCHAR, max_length=length, nullable=True, timeout=60)
                    except Exception:
                        if name not in describe():
                            raise
                    fields = describe()
                if fields[name]["type"] != DataType.VARCHAR or not fields[name].get("nullable") or int(fields[name]["params"]["max_length"]) < length:
                    raise ValueError(f"Incompatible compilation field {name}")
            self._fields = fields
        return self._fields

    def _filter(self, keys: list[str]) -> str:
        if not keys or any(not re.fullmatch(r"cmp:[a-f0-9]{32}", k) for k in keys):
            raise ValueError("Invalid compilation keys")
        return f"kb_id == {json.dumps(self.kb_id)} && compile_tenant == {json.dumps(self.tenant_id)} && compile_kwd is not null && pk in {json.dumps(keys)}"

    def write(self, rows: list[Row], *, rank_only: bool = False) -> list[Row]:
        if not rows or not self.native:
            return rows
        fields = self._schema()
        manifests = []
        physical = []
        for row in rows:
            if not row.get("id") or not row.get("compile_kwd") or row.get("kb_id", self.kb_id) != self.kb_id or row.get("tenant_id", self.tenant_id) != self.tenant_id:
                raise ValueError("Invalid compiled row scope")
            doc = {**row, "kb_id": self.kb_id}
            vector_keys = [k for k in doc if _VECTOR.fullmatch(k)]
            if len(vector_keys) > 1:
                raise ValueError("Ambiguous embedding field")
            vec = vector_keys[0] if vector_keys else ""
            embedding = {}
            if vec:
                if vec not in fields or fields[vec]["type"] != DataType.FLOAT_VECTOR:
                    raise ValueError("Compilation vector must match the dataset embedding field")
                embedding[vec] = _vector(doc.pop(vec), int(fields[vec]["params"]["dim"]))
            if rank_only:
                # Private KNN snapshots never serve document reads. Keep
                # one vector head, even for a multi-part wiki or graph.
                doc = {k: doc[k] for k in ("id", "kb_id", "doc_id", "compile_kwd", "scope_kwd") if k in doc}
            # Split by Unicode code points at a worst-case four UTF-8 bytes
            # each, preserving large graphs and Markdown without truncation.
            sources = {k: doc.pop(k) for k in _WIKI_SOURCES if k in doc} if doc["compile_kwd"].startswith(("wiki_", "artifact_")) else {}
            encoded = json.dumps(doc, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            parts = []
            for start in range(0, len(encoded), 16000):
                key = "cmp:" + uuid4().hex
                parts.append(key)
                physical.append(
                    {
                        "pk": key,
                        "id": key,
                        "doc_id": doc.get("doc_id") or self.kb_id,
                        "kb_id": self.kb_id,
                        "compile_tenant": self.tenant_id,
                        "compile_kwd": doc["compile_kwd"],
                        **({"scope_kwd": doc["scope_kwd"]} if doc.get("scope_kwd") else {}),
                        **({"parent_kwd": doc["parent_kwd"]} if doc.get("parent_kwd") else {}),
                        "compile_payload": encoded[start : start + 16000],
                        "available_int": 0,
                        "content_with_weight": str(doc.get("content_with_weight") or doc.get("md_with_weight") or "")[:16000] if not start else "",
                        **(embedding if not start else {}),
                    }
                )
            manifests.append({**{k: v for k, v in doc.items() if k in _MANIFEST}, **sources, "parts": parts, "vector_field": vec})
        try:
            for batch in batched(physical, 64, strict=False):
                errors = self.store.insert(list(batch), self.collection, self.kb_id)
                if errors:
                    raise RuntimeError(f"Milvus compilation write failed ({len(errors)} errors)")
            self._verify(manifests)
        except BaseException:
            self.remove(manifests)
            raise
        return manifests

    def _verify(self, manifests: list[Row]) -> None:
        for keys in batched((key for item in manifests for key in item["parts"]), 256, strict=False):
            result = self.store.get_client().query(self.collection, filter=self._filter(list(keys)), output_fields=["count(*)"], consistency_level="Strong")
            if result[0]["count(*)"] != len(keys):
                raise RuntimeError("Incomplete Milvus compilation write")

    def reusable(self, manifests: list[Row]) -> set[str]:
        """Only reuse complete immutable records in this tenant and dataset.

        A missing part is repairable from the source. Storage errors must abort
        the publication instead of treating all existing records as missing.
        """
        if not self.native:
            return {m["id"] for m in manifests if "parts" not in m}
        present: set[str] = set()
        for batch in batched((part for m in manifests for part in m.get("parts", [])), 256, strict=False):
            rows = self.store.get_client().query(self.collection, filter=self._filter(list(batch)), output_fields=["pk"], consistency_level="Strong")
            present.update(r["pk"] for r in rows)
        return {m["id"] for m in manifests if m.get("parts") and present.issuperset(m["parts"])}

    def read(self, manifests: list[Row]) -> list[Row]:
        native = [r for r in manifests if "parts" in r]
        if not native:
            return manifests
        fields = ["pk", "compile_payload", "compile_kwd", *sorted({m["vector_field"] for m in native if m.get("vector_field")})]
        found = {}
        for keys in batched((k for m in native for k in m["parts"]), 64, strict=False):
            records = self.store.get_client().query(self.collection, filter=self._filter(list(keys)), output_fields=fields, consistency_level="Strong")
            found.update({r["pk"]: r for r in records})
        rows = []
        for m in manifests:
            if "parts" not in m:
                rows.append(m)
                continue
            parts = [found[k] for k in m["parts"]]
            row = json.loads("".join(p["compile_payload"] for p in parts))
            if row["id"] != m["id"] or row["kb_id"] != self.kb_id or any(p["compile_kwd"] != row["compile_kwd"] for p in parts):
                raise ValueError("Mismatched compiled record")
            # The SQL migration only renames approved Wiki manifests. Their
            # immutable bodies can still use the previous name. Session graph
            # synthesis keeps artifact_page under its original manifest.
            if row["compile_kwd"] != m["compile_kwd"]:
                if not m["compile_kwd"].startswith("wiki_") or row["compile_kwd"] != "artifact_" + m["compile_kwd"][5:]:
                    raise ValueError("Mismatched compilation kind")
                row["compile_kwd"] = m["compile_kwd"]
                if "artifact_slug_kwd" in row:
                    row["wiki_slug_kwd"] = row.pop("artifact_slug_kwd")
            if row["compile_kwd"].startswith(("wiki_", "artifact_")):
                row.update({k: m[k] for k in _WIKI_SOURCES if k in m})
            if vec := m.get("vector_field"):
                row[vec] = [float(n) for n in parts[0][vec]]
            rows.append(row)
        return rows

    def remove(self, manifests: list[Row]) -> None:
        for keys in batched((k for m in manifests for k in m.get("parts", [])), 256, strict=False):
            self.store.get_client().delete(self.collection, filter=self._filter(list(keys)), consistency_level="Strong")

    def remove_verified(self, manifests: list[Row]) -> None:
        self.remove(manifests)
        for keys in batched((k for m in manifests for k in m.get("parts", [])), 256, strict=False):
            result = self.store.get_client().query(self.collection, filter=self._filter(list(keys)), output_fields=["count(*)"], consistency_level="Strong")
            if result[0]["count(*)"]:
                raise RuntimeError("Incomplete Milvus compilation cleanup")

    def rank(self, manifests: list[Row], vector: list[float | int], limit: int, threshold: float = -1.0) -> list[Row]:
        """Search only heads from the active snapshot, before top-k selection."""
        field = f"q_{len(vector)}_vec"
        query = _vector(vector, len(vector))
        if not self.native:
            from core.utils.compilation_store import similarity

            scored = [{**m, "_score": similarity(m[field], query)} for m in manifests if m.get(field)]
            return sorted((r for r in scored if r["_score"] >= threshold), key=lambda r: -r["_score"])[:limit]
        if any(m.get("vector_field") and m["vector_field"] != field for m in manifests):
            raise ValueError("Incompatible embedding dimension")
        heads = {m["parts"][0]: m for m in manifests if m.get("vector_field") == field}
        hits = []
        for batch in batched(heads, 512, strict=False):
            response = self.store.get_client().search(
                collection_name=self.collection,
                data=[query],
                anns_field=field,
                filter=self._filter(list(batch)),
                limit=min(len(batch), limit),
                consistency_level="Strong",
                search_params={"metric_type": "COSINE", "params": {"nprobe": 128}},
            )
            hits.extend((float(item["distance"]), item.get("pk") or item["id"]) for item in response[0] if float(item["distance"]) >= threshold)
        best = sorted(hits, reverse=True)[:limit]
        return [{**heads[key], "_score": score} for score, key in best]
