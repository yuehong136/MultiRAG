import asyncio

import core.flow.utils as flow_utils
from core.flow.utils import hierarchical_merge, split_chunks


def test_utils_token_chunker_reuses_runtime_json_fields_and_raw_image():
    chunks = asyncio.run(
        split_chunks(
            {
                "output_format": "json",
                "json": [
                    {
                        "text": "Intro text.",
                        "doc_type_kwd": "text",
                        "position_int": [[0, 10, 20, 30, 40]],
                    },
                    {
                        "text": "Picture caption.",
                        "doc_type_kwd": "image",
                        "image": "raw-image",
                    },
                ],
            },
            chunk_token_size=1024,
            delimiters=[],
            image_context_size=16,
        )
    )

    assert chunks[0]["doc_type_kwd"] == "text"
    assert chunks[0]["position_int"] == [(1, 10, 20, 30, 40)]
    assert chunks[0]["page_num_int"] == [1]
    assert chunks[1]["doc_type_kwd"] == "image"
    assert chunks[1]["image"] == "raw-image"
    assert "Intro text." in chunks[1]["text"]


def test_utils_title_chunker_uses_runtime_hierarchy_and_preserves_source_chunks():
    result = asyncio.run(
        hierarchical_merge(
            [
                {"content_with_weight": "1 Intro", "position_int": [(1, 1, 2, 3, 4)]},
                {"content_with_weight": "Intro body"},
                {"content_with_weight": "2 Next", "position_int": [(2, 1, 2, 3, 4)]},
                {"content_with_weight": "Next body"},
            ],
            levels=[[r"^\d+ "]],
            hierarchy=1,
        )
    )

    chapters = result["chapters"]
    assert [chapter["chunk_indices"] for chapter in chapters] == [[0, 1], [2, 3]]
    assert chapters[0]["title"] == "1 Intro"
    assert chapters[0]["position_int"] == [(1, 1, 2, 3, 4)]
    assert [chunk["content_with_weight"] for chunk in chapters[1]["chunks"]] == ["2 Next", "Next body"]


def test_utils_removed_old_splitter_aliases():
    assert hasattr(flow_utils, "FlowTokenChunker")
    assert hasattr(flow_utils, "FlowTitleChunker")
    assert not hasattr(flow_utils, "FlowSplitter")
    assert not hasattr(flow_utils, "FlowHierarchicalMerger")


def test_analyze_document_request_preserves_chunker_config_fields():
    from api.apps.document_app import AnalyzeDocumentRequest

    request = AnalyzeDocumentRequest.model_validate(
        {
            "processing_strategy": "hierarchical",
            "splitter_config": {
                "chunk_token_size": 512,
                "delimiters": ["\n\n", "\n"],
                "overlapped_percent": 0.1,
                "children_delimiters": ["@@"],
            },
            "hierarchical_config": {
                "levels": [[r"^\d+ "]],
                "hierarchy": 1,
                "method": "group",
                "include_heading_content": True,
            },
        }
    )

    assert request.splitter_config.model_dump() == {
        "chunk_size": 256,
        "overlap": 0,
        "drop_empty": False,
        "drop_duplicates": False,
        "delimiter_mode": "token_size",
        "chunk_token_size": 512,
        "delimiters": ["\n\n", "\n"],
        "overlapped_percent": 0.1,
        "children_delimiters": ["@@"],
    }
    assert request.hierarchical_config.model_dump() == {
        "levels": [[r"^\d+ "]],
        "hierarchy": 1,
        "method": "group",
        "include_heading_content": True,
    }


def test_analyze_token_overlap_preserves_non_token_boundaries() -> None:
    first, second = "甲📚" * 30, "乙🧪" * 22
    data = {"output_format": "text", "text": first + "\r\n\r\n" + second}
    original = first + "\n\n" + second
    from common.token_utils import num_tokens_from_string

    normalized = asyncio.run(split_chunks(data, chunk_token_size=8, overlapped_percent=20))
    assert asyncio.run(split_chunks(data, chunk_token_size=8, overlapped_percent=0.2)) == normalized
    assert all(num_tokens_from_string(row["text"]) <= 8 for row in normalized)
    assert len("".join(row["text"] for row in normalized)) > len(original)
    without_overlap = asyncio.run(split_chunks(data, chunk_token_size=8, delimiter_mode="token_size", overlapped_percent=0))
    assert "".join(row["text"] for row in without_overlap) == original
    assert all(num_tokens_from_string(row["text"]) <= 8 for row in without_overlap)
    for mode, expected in (("delimiter", [first + "\n\n", second]), ("one", [data["text"]])):
        chunks = asyncio.run(split_chunks(data, chunk_token_size=8, delimiter_mode=mode, overlapped_percent=20))
        assert [row["text"] for row in chunks] == expected
    explicit = asyncio.run(split_chunks({"output_format": "text", "text": first + "|" + second}, delimiters=["`|`"], chunk_token_size=8, overlapped_percent=20))
    assert [row["text"] for row in explicit] == [first, second]
