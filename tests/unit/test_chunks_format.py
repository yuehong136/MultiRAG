import json
from types import SimpleNamespace

import numpy as np

from api.db.services.conversation_service import structure_answer
from core.prompts.generator import chunks_format


def test_chunks_format_keeps_knowledge_graph_content_with_weight() -> None:
    reference = {
        "chunks": [
            {
                "chunk_id": "kg-chunk-1",
                "content_with_weight": "---- Entities ----\nentity,data",
                "docnm_kwd": "Related content in Knowledge Graph",
                "kb_id": "kb-1",
                "positions": [],
            }
        ]
    }

    chunks = chunks_format(reference)

    assert chunks[0]["content"] == "---- Entities ----\nentity,data"
    assert chunks[0]["document_name"] == "Related content in Knowledge Graph"


def test_weighted_citation_and_scores_survive_session_storage() -> None:
    raw = {
        "content_with_weight": "weighted",
        "content": "fallback",
        "text": "old",
        "positions": [[np.int64(1), np.int32(2)]],
        "similarity": float("nan"),
        "vector_similarity": np.float32("inf"),
        "term_similarity": float("-inf"),
    }
    public = {"content": "public", "similarity": 0.0, "vector_similarity": np.float32(0.25), "term_similarity": None}
    conversation = SimpleNamespace(message=[], reference=[{}])
    source = {"answer": "reply", "reference": {"chunks": [raw, public]}}
    answer = structure_answer(conversation, source, "message", "session")
    assert source["reference"]["chunks"][0] is raw and "id" not in source
    stored = json.loads(json.dumps(conversation.reference, allow_nan=False))[0]
    assert stored == answer["reference"]
    first, second = stored["chunks"]
    assert first["positions"] == [[1, 2]]
    assert first["content"] == "weighted" and second["content"] == "public"
    assert first["similarity"] is None and first["vector_similarity"] is None and first["term_similarity"] is None
    assert second["similarity"] == 0.0 and second["vector_similarity"] == 0.25 and second["term_similarity"] is None
    assert np.isnan(raw["similarity"]) and np.isinf(raw["vector_similarity"])
    assert chunks_format(stored) == stored["chunks"]


def test_figure_aliases_survive_null_public_fields_and_reopen() -> None:
    raw = {
        "chunk_id": "figure",
        "doc_id": "report",
        "kb_id": "dataset",
        "image_id": None,
        "img_id": "dataset-figure",
        "positions": None,
        "position_int": [[1, 2, 3, 4, 5]],
        "doc_type_kwd": "image",
    }
    result = structure_answer(None, {"answer": "fig. 1", "reference": {"chunks": [raw]}}, "message", "session")
    chunk = result["reference"]["chunks"][0]
    assert chunk["id"] == "figure" and chunk["dataset_id"] == "dataset" and chunk["document_id"] == "report"
    assert chunk["image_id"] == "dataset-figure" and chunk["positions"] == raw["position_int"]
    assert chunks_format(result["reference"]) == [chunk]
