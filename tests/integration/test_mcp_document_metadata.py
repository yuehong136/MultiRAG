"""Real MCP and REST listeners, authorization and SQL. Only ranking/model IO and a page fault are controlled."""

import asyncio
import errno
import hashlib
import importlib.util
import secrets
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
import uvicorn
from fastmcp import Client
from sqlalchemy.orm import Session

from api.db.db_models import APIToken, Document, DocumentMetadata, Knowledgebase
from common.constants import RetCode
from mcp.shared.exceptions import MCPError
from tests.support.resource_journal import ResourceJournal
from tests.support.retrieval_rerank_api import rerank_api as rerank_api


@asynccontextmanager
async def _mcp_endpoint(module: Any, journal: ResourceJournal) -> AsyncIterator[str]:
    module.create_mcp_server()
    server = uvicorn.Server(uvicorn.Config(module.create_starlette_app(), access_log=False, log_level="error"))
    with socket.socket() as listener:
        for _ in range(32):
            address = ("127.0.0.1", 20000 + secrets.randbelow(40000))
            journal.event("reserve-mcp-listener", host=address[0], port=address[1])
            try:
                listener.bind(address)
                break
            except OSError as error:
                if error.errno != errno.EADDRINUSE:
                    raise
        else:
            raise RuntimeError("Cannot bind MCP test listener")
        journal.event("mcp-listener-bound", host=address[0], port=address[1])
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(30):
                while not server.started:
                    assert not task.done()
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{address[1]}/mcp"
        finally:
            server.should_exit = True
            async with asyncio.timeout(15):
                await task
            listener.close()
            with socket.socket() as probe:
                closed = probe.connect_ex(address) != 0
                journal.event("mcp-listener-cleanup-readback", host=address[0], port=address[1], absent=closed)
                assert closed


async def test_metadata_pagination_through_host_client(rerank_api: dict[str, Any]) -> None:
    env = rerank_api
    journal = env["journal"]
    dataset = env["ids"]["own"]
    owner = env["owners"]["caller"]
    ids = [f"{i:032x}" for i in range(61)]
    second, other = uuid4().hex, uuid4().hex
    journal.event(
        "reserve-mcp-sql",
        database=env["engine"].url.database,
        dataset=dataset,
        documents=ids,
        token_hashes=[hashlib.sha256(token.encode()).hexdigest() for token in (second, other)],
        owners=[owner, env["owners"]["foreign"]],
        source_hash=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    )

    def seed(start: int, end: int) -> None:
        # Keep fixture writes off the app's monitored request connections.
        engine = sa.create_engine(env["engine"].url)
        try:
            with Session(engine) as db:
                if start == 0:
                    db.add(APIToken(tenant_id=owner, token=second, name="second"))
                    db.add(APIToken(tenant_id=env["owners"]["foreign"], token=other, name="foreign"))
                else:
                    db.execute(sa.update(Knowledgebase).where(Knowledgebase.id == dataset).values(name="updated"))
                    db.execute(sa.update(DocumentMetadata).where(DocumentMetadata.id == ids[0]).values(meta_fields={"index": -1}))
                for index in range(start, end):
                    db.add(Document(id=ids[index], kb_id=dataset, created_by=owner, parser_id="naive", type="doc", name=f"{index}.txt"))
                    db.add(DocumentMetadata(id=ids[index], kb_id=dataset, tenant_id=owner, meta_fields={"index": index}))
                # The before_insert listener replaces constructor timestamps.
                db.flush()
                db.execute(sa.update(Document).where(Document.kb_id == dataset).values(create_time=1000))
                db.commit()
        finally:
            engine.dispose()

    def readback() -> tuple[int, int, str, dict]:
        with Session(env["engine"]) as db:
            rows = db.scalar(sa.select(sa.func.count()).select_from(Document).where(Document.kb_id == dataset))
            dates = db.scalar(sa.select(sa.func.count(sa.distinct(Document.create_time))).where(Document.kb_id == dataset))
            name = db.get_one(Knowledgebase, dataset).name
            meta = db.get_one(DocumentMetadata, ids[0]).meta_fields
            journal.event("mcp-sql-readback", rows=rows, distinct_dates=dates, name=name, metadata=meta)
            return rows, dates, name, meta

    def ranks(*args: Any, **kwargs: Any) -> dict:
        assert kwargs["kb_ids"] == [dataset]
        chunks = [{"chunk_id": i, "doc_id": i, "kb_id": dataset, "content_with_weight": "match", "docnm_kwd": "source"} for i in (ids[59], ids[0])]
        return {"total": len(chunks), "chunks": chunks, "doc_aggs": []}

    await asyncio.to_thread(seed, 0, 60)
    assert await asyncio.to_thread(readback) == (60, 1, "own", {"index": 0})
    env["fetch"].side_effect = ranks
    spec = importlib.util.spec_from_file_location("multirag_metadata_live_mcp", Path(__file__).resolve().parents[2] / "mcp/server/server.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.MODE = module.LaunchMode.HOST
    module.BASE_URL = env["base"]
    module.TRANSPORT_SSE_ENABLED = False
    module.RATE_LIMIT_RPS = 1000.0
    pages: list[tuple[int, int]] = []
    selections: list[tuple[list[str], int]] = []
    fail_second = False

    async def trace(response: httpx.Response) -> None:
        await response.aread()
        body = response.json()
        url = response.request.url
        journal.event("mcp-rest-response", path=url.path, query=str(url.params), status=response.status_code, code=body["code"])
        if url.path.endswith("/datasets"):
            selections.append((url.params.get_list("ids"), body["code"]))
        if url.path.endswith("/documents"):
            assert url.params["page_size"] == "30" and url.params["orderby"] == "create_time"
            assert response.status_code == 200 and body["code"] == 0
            page = int(url.params["page"])
            pages.append((page, len(body["data"]["docs"])))
            if fail_second and page == 2:
                raise httpx.ReadError("controlled page failure")

    async def retrieve(client: Client, *, refresh: bool = False) -> list[dict]:
        arguments = {"question": "metadata", "dataset_ids": [dataset], "force_refresh": refresh}
        journal.event("reserve-mcp-request", arguments=arguments, inject_read_error=fail_second)
        pages.clear()
        result = await client.call_tool("multirag_retrieval", arguments)
        assert result.structured_content is not None
        chunks = result.structured_content["chunks"]
        assert [chunk["document_id"] for chunk in chunks] == [ids[59], ids[0]]
        assert all(chunk["content"] == "match" for chunk in chunks)
        journal.event("mcp-result", pages=pages, dataset=chunks[0]["dataset_name"], metadata=[chunk.get("document_metadata", {}).get("meta_fields") for chunk in chunks])
        return chunks

    module._get_connector()._client = httpx.AsyncClient(event_hooks={"response": [trace]})
    async with _mcp_endpoint(module, journal) as address, Client(address, auth=env["token"]) as client:
        initial = await retrieve(client)
        assert pages == [(1, 30), (2, 30), (3, 0)]
        assert initial[0]["dataset_name"] == "own"
        assert initial[1]["document_metadata"]["meta_fields"] == {"index": 0}
        await asyncio.to_thread(seed, 60, 61)
        expected = (61, 1, "updated", {"index": -1})
        assert await asyncio.to_thread(readback) == expected
        assert await retrieve(client) == initial and not pages
        async with Client(address, auth=second) as another:
            updated = await retrieve(another)
            assert pages == [(1, 30), (2, 30), (3, 1)]
            assert updated[0]["dataset_name"] == "updated" and updated[1]["document_metadata"]["meta_fields"] == {"index": -1}
        async with Client(address, auth=other) as denied:
            calls = env["fetch"].call_count
            journal.event("reserve-foreign-mcp-request", dataset=dataset)
            pages.clear()
            selections.clear()
            with pytest.raises(MCPError, match="One or more datasets are missing or inaccessible") as rejected:
                await denied.call_tool("multirag_retrieval", {"question": "metadata", "dataset_ids": [dataset]})
            assert selections == [([dataset], RetCode.DATA_ERROR)]
            assert dataset not in str(rejected.value)
            assert env["fetch"].call_count == calls and not pages
            journal.event("foreign-denied-before-ranking", error_code=rejected.value.code, document_requests=len(pages))
        fail_second = True
        failed = await retrieve(client, refresh=True)
        assert pages == [(1, 30), (2, 30)] and all("document_metadata" not in chunk for chunk in failed)
        fail_second = False
        assert await retrieve(client) == updated and pages == [(1, 30), (2, 30), (3, 1)]
        assert await retrieve(client, refresh=True) == updated and pages == [(1, 30), (2, 30), (3, 1)]
        assert await retrieve(client) == updated and not pages
        assert not env["writes"] and await asyncio.to_thread(readback) == expected
