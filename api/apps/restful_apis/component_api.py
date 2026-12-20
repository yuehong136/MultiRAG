"""Describe executable canvas nodes without loading a workflow or constructing nodes."""

from typing import Annotated, TypedDict

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from api.utils.api_utils import async_current_user

router = APIRouter()


class Descriptor(TypedDict):
    name: str
    category: str
    inputs: dict[str, str]
    outputs: dict[str, str]


def _components(categories: set[str]) -> list[Descriptor]:
    # Resolve the same registries as component_class after API initialization.
    # Tools are bound to agent nodes separately.
    from agent import component
    from agent.component.base import ComponentBase
    from core import flow
    from core.flow.chunker.schema import TokenChunkerFromUpstream
    from core.flow.chunker.title_chunker.schema import TitleChunkerFromUpstream
    from core.flow.compiler.schema import CompilerFromUpstream
    from core.flow.parser.schema import ParserFromUpstream
    from core.flow.tokenizer.schema import TokenizerFromUpstream

    schemas = {
        "Parser": ParserFromUpstream,
        "Compiler": CompilerFromUpstream,
        "TokenChunker": TokenChunkerFromUpstream,
        "TitleChunker": TitleChunkerFromUpstream,
        "Tokenizer": TokenizerFromUpstream,
    }
    chunk_outputs = {"output_format": "chunks", "chunks": "List of chunk objects"}
    outputs = {
        "File": {"name": "Source document name", "file": "Uploaded file descriptor"},
        "Parser": {"output_format": "Parsed format", "file": "File metadata", "json": "Structured blocks", "text": "Plain text", "markdown": "Markdown text", "html": "HTML text"},
        "TokenChunker": chunk_outputs,
        "TitleChunker": chunk_outputs,
        "Tokenizer": {**chunk_outputs, "embedding_token_consumption": "Token count if embedded"},
        "Extractor": chunk_outputs,
        "Compiler": chunk_outputs,
    }
    result: list[Descriptor] = []
    for category, registry in (("agent", component), ("ingestion", flow)):
        if categories and category not in categories:
            continue
        for name in registry.__all__:
            cls = getattr(registry, name)
            if not isinstance(cls, type) or not issubclass(cls, ComponentBase) or getattr(cls, "component_name", None) != name:
                continue
            # Keep the saved DSL executable without advertising the retired node.
            if name == "PipelineChunker":
                continue
            inputs: dict[str, str] = {}
            if name in schemas:
                inputs = {field.alias or key: field.description or key for key, field in schemas[name].model_fields.items()}
            elif name == "File":
                inputs = {"file": "Authorized files from the workflow input"}
            elif name == "Extractor":
                inputs = {"chunks": "Chunks resolved from configured input variables"}
            result.append(Descriptor(name=name, category=category, inputs=inputs, outputs=outputs.get(name, {})))
    return sorted(result, key=lambda item: item["name"])


@router.get("/components", dependencies=[Depends(async_current_user)])
def list_components(category: Annotated[list[str] | None, Query()] = None) -> JSONResponse:
    categories = set()
    for raw in category or ():
        for token in raw.split(","):
            value = token.strip().lower()
            if not value:
                continue
            if value not in {"agent", "ingestion", "shared"}:
                return JSONResponse({"code": 400, "message": f"unknown category: {value}", "data": None}, status_code=400)
            categories.add(value)
    return JSONResponse({"code": 0, "message": "success", "data": _components(categories)})
