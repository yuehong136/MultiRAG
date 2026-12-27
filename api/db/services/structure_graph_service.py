"""Read published graph data without exposing internal column names."""

from __future__ import annotations

import json
from typing import Any

Data = dict[str, Any]


def read_graph(row: Data) -> Data:
    graph: Data = json.loads(row["content_with_weight"])
    for entity in graph.get("entities", []):
        # Graphs published before the spelling correction remain readable.
        if "discription" in entity:
            legacy = entity.pop("discription")
            entity["description"] = entity.get("description") or legacy or ""
    return graph
