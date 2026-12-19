"""Atomic, dataset-scoped feedback for Elasticsearch and OpenSearch."""

from typing import Any

from common.constants import PAGERANK_FLD

_SCRIPT = """
def kb = ctx._source.kb_id;
if (kb instanceof List && kb.size() == 1) { kb = kb[0]; }
if (kb != params.dataset || ctx._source.id != params.chunk) {
    ctx.op = 'noop';
    return;
}
double current = 0.0;
def value = ctx._source[params.field];
if (value != null) {
    current = value instanceof Number ? ((Number)value).doubleValue() : Double.parseDouble(value.toString());
}
double next = Math.max(params.minimum, Math.min(params.maximum, current + params.delta));
if (next <= 0.0) {
    ctx._source.remove(params.field);
} else {
    ctx._source[params.field] = next;
}
"""


def pagerank_script(dataset: str, chunk: str, delta: float, minimum: float, maximum: float) -> dict[str, Any]:
    return {
        "lang": "painless",
        "source": _SCRIPT,
        "params": {"dataset": dataset, "chunk": chunk, "field": PAGERANK_FLD, "delta": float(delta), "minimum": float(minimum), "maximum": float(maximum)},
    }
