"""MCP server 数据集发现与错误透传的打桩测试。

mcp/server/server.py 不是包（与 MCP SDK 的 ``mcp`` 包同名目录、无 __init__.py），
用 importlib 按文件路径加载，避免 shadow 掉 fastmcp 依赖的 SDK 包。
"""

import importlib.util
from pathlib import Path

import pytest
from fastmcp.exceptions import ToolError

_SERVER_PATH = Path(__file__).resolve().parents[2] / "mcp" / "server" / "server.py"
_spec = importlib.util.spec_from_file_location("multirag_mcp_server_module", _SERVER_PATH)
assert _spec is not None and _spec.loader is not None
server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(server)


class FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        return self._payload


def _make_connector(pages: list[FakeResponse | None], page_size: int = 2):
    """构造一个 _get 被打桩的 connector，按调用次序返回 pages 中的响应。"""
    connector = server.MultiRAGConnector(base_url="http://stub")
    connector._DATASET_PAGE_SIZE = page_size
    calls: list[dict] = []

    async def fake_get(path, api_key, params=None):
        calls.append({"path": path, "params": dict(params or {})})
        return pages[len(calls) - 1]

    connector._get = fake_get
    return connector, calls


def _dataset(idx: str) -> dict:
    return {"id": idx, "name": f"ds-{idx}", "description": "", "embedding_model": "bge-m3"}


async def test_list_datasets_structured_paginates_until_total_and_dedupes():
    pages = [
        FakeResponse({"code": 0, "data": [_dataset("a"), _dataset("b")], "total_datasets": 3}),
        # 与上一页有重叠，验证跨页去重
        FakeResponse({"code": 0, "data": [_dataset("b"), _dataset("c")], "total_datasets": 3}),
    ]
    connector, calls = _make_connector(pages)

    datasets = await connector.list_datasets_structured("key")

    assert [d["id"] for d in datasets] == ["a", "b", "c"]
    assert [c["params"]["page"] for c in calls] == [1, 2]
    assert all(c["params"]["page_size"] == 2 for c in calls)


@pytest.mark.parametrize("extra", [{}, {"total": 2}, {"total_datasets": True}, {"total_datasets": 2, "retcode": 0}])
async def test_list_datasets_rejects_missing_total_and_retired_envelopes(extra: dict) -> None:
    connector, calls = _make_connector([FakeResponse({"code": 0, "data": [_dataset("a"), _dataset("b")], **extra})])
    with pytest.raises(ToolError):
        await connector.list_datasets_structured("key")
    assert len(calls) == 1


async def test_full_discovery_reads_distinct_short_pages_until_total() -> None:
    connector, calls = _make_connector([FakeResponse({"code": 0, "data": [_dataset(value)], "total_datasets": 2}) for value in ("a", "b")])
    assert [row["id"] for row in await connector.list_datasets_structured("key")] == ["a", "b"]
    assert [call["params"]["page"] for call in calls] == [1, 2]


async def test_fetch_datasets_page_surfaces_backend_error_message():
    pages = [FakeResponse({"code": 102, "message": "Invalid API key"})]
    connector, _ = _make_connector(pages)

    with pytest.raises(ToolError, match="Invalid API key"):
        await connector.list_datasets_structured("key")


async def test_fetch_datasets_page_surfaces_http_error_message():
    pages = [FakeResponse({"message": "Unauthorized"}, status_code=401)]
    connector, _ = _make_connector(pages)

    with pytest.raises(ToolError, match="Unauthorized"):
        await connector.list_datasets_structured("key")


async def test_resolve_retrieval_dataset_ids_raises_when_no_datasets():
    pages = [FakeResponse({"code": 0, "data": [], "total_datasets": 0})]
    connector, _ = _make_connector(pages)

    with pytest.raises(ToolError, match="No accessible datasets"):
        await connector._resolve_retrieval_dataset_ids("key", [])


async def test_list_datasets_uses_actual_rest_total_datasets_field() -> None:
    pages = [FakeResponse({"code": 0, "data": [_dataset("a"), _dataset("b")], "total_datasets": 3}), FakeResponse({"code": 0, "data": [_dataset("c")], "total_datasets": 3})]
    connector, calls = _make_connector(pages)
    assert [row["id"] for row in await connector.list_datasets_structured("key")] == ["a", "b", "c"]
    assert len(calls) == 2


async def test_list_datasets_nonprogress_does_not_return_partial_success() -> None:
    pages = [FakeResponse({"code": 0, "data": [_dataset("a")], "total_datasets": 3}), FakeResponse({"code": 0, "data": [_dataset("a")], "total_datasets": 3})]
    connector, _ = _make_connector(pages)
    with pytest.raises(ToolError, match="stopped before"):
        await connector.list_datasets_structured("key")


@pytest.mark.parametrize(
    "payload",
    [
        {"code": 0, "total_datasets": 0},
        {"code": 0, "data": {}, "total_datasets": 0},
        {"code": 0, "data": None},
        {"code": 0, "data": [{"id": "one"}], "total_datasets": 0},
        {"code": 0, "data": [{"id": "one"}], "total_datasets": None},
        {"code": 0, "data": [{"id": "one"}], "total_datasets": 1, "total": 2},
        {"code": 0, "data": [{"id": 1}], "total_datasets": 1},
    ],
)
async def test_list_datasets_rejects_missing_inventory_and_inconsistent_totals(payload: dict) -> None:
    connector, _ = _make_connector([FakeResponse(payload)])
    with pytest.raises(ToolError):
        await connector.list_datasets_structured("key")


async def test_list_datasets_rejects_accumulated_inventory_larger_than_total() -> None:
    connector, _ = _make_connector(
        [FakeResponse({"code": 0, "data": [_dataset("one")], "total_datasets": 2}), FakeResponse({"code": 0, "data": [_dataset("two"), _dataset("three")], "total_datasets": 2})]
    )
    with pytest.raises(ToolError, match="Invalid dataset total"):
        await connector.list_datasets_structured("key")


async def test_list_datasets_accepts_explicit_empty_inventory() -> None:
    connector, _ = _make_connector([FakeResponse({"code": 0, "data": [], "total_datasets": 0})])
    assert await connector.list_datasets_structured("key") == []


@pytest.mark.parametrize("tail", [{"code": 0, "data": []}, {"code": 0, "data": [], "total_datasets": 100}])
async def test_list_datasets_retains_first_total_across_later_pages(tail: dict) -> None:
    rows = [_dataset(str(index)) for index in range(100)]
    connector, _ = _make_connector([FakeResponse({"code": 0, "data": rows, "total_datasets": 106}), FakeResponse(tail)], page_size=100)
    with pytest.raises(ToolError, match=r"Invalid dataset total|changed between"):
        await connector.list_datasets_structured("key")


async def test_single_page_preserves_filters_and_order() -> None:
    connector, calls = _make_connector([FakeResponse({"code": 0, "data": [_dataset("b")], "total_datasets": 132})], page_size=100)
    assert [d["id"] for d in await connector.list_datasets_structured("key", page=2, page_size=100, id="b", name="ds-b", orderby="update_time", desc=False)] == ["b"]
    assert calls == [{"path": "/datasets", "params": {"page": 2, "page_size": 100, "id": "b", "name": "ds-b", "orderby": "update_time", "desc": False}}]


@pytest.mark.parametrize("size", [-1, 0, 101, 1000, True, "1", 1.2])
async def test_invalid_window_never_uses_a_default_or_clamps_the_value(size: object) -> None:
    connector, calls = _make_connector([], page_size=100)
    with pytest.raises(ToolError, match="pagination"):
        await connector.list_datasets_structured("key", page_size=size)
    with pytest.raises(ToolError, match="pagination"):
        await connector.list_chats(api_key="key", page_size=size)
    assert calls == []


async def test_full_discovery_rejects_short_repeated_page() -> None:
    connector, _ = _make_connector([FakeResponse({"code": 0, "data": [_dataset("a"), _dataset("b")], "total_datasets": 3}), FakeResponse({"code": 0, "data": [_dataset("a")], "total_datasets": 3})])
    with pytest.raises(ToolError, match="progress"):
        await connector.list_datasets_structured("key")


async def test_list_chats_filters_private_fields_and_forwards_paging() -> None:
    rows = [{"id": "a", "name": "Demo", "description": None, "prompt_config": {"system": "private"}}]
    connector, calls = _make_connector([FakeResponse({"code": 0, "data": {"chats": rows, "total": 4}})])
    chats = await connector.list_chats(api_key="key", page=2, page_size=3)
    assert [item.model_dump() for item in chats] == [{"id": "a", "name": "Demo", "description": ""}]
    assert calls == [{"path": "/chats", "params": {"page": 2, "page_size": 3, "orderby": "create_time", "desc": True}}]


@pytest.mark.parametrize(
    "payload",
    [{"code": 403}, {"code": 0, "data": {}}, {"code": 0, "data": [{"id": "a", "name": "retired"}]}, {"code": 0, "data": {"chats": [{"name": "bad"}], "total": 1}}, {"code": 0, "data": {"chats": []}}],
)
async def test_list_chats_rejects_invalid_results(payload: dict) -> None:
    connector, _ = _make_connector([FakeResponse(payload)])
    with pytest.raises(ToolError):
        await connector.list_chats(api_key="key")


async def test_explicit_retrieval_is_bounded_ordered_and_exposes_only_the_current_model_field() -> None:
    ids = [f"{i:032x}" for i in range(10, 13)]
    connector, calls = _make_connector(
        [
            FakeResponse({"code": 0, "data": [_dataset(ids[1]), _dataset(ids[0])], "total_datasets": 2}),
            FakeResponse({"code": 0, "data": [_dataset(ids[2])], "total_datasets": 1}),
        ]
    )
    assert await connector._resolve_retrieval_dataset_ids("key", [*ids, ids[0].upper(), "00000000-0000-0000-0000-00000000000A"]) == ids
    assert [(call["path"], call["params"]["ids"], call["params"]["page_size"]) for call in calls] == [("/datasets", ids[:2], 2), ("/datasets", ids[2:], 1)]
    assert set(server.DatasetInfo.model_fields) == {"id", "name", "description", "embedding_model"}
    connector, _ = _make_connector([FakeResponse({"code": 0, "data": [{"id": "one", "name": "display", "embd_id": "retired"}], "total_datasets": 1})])
    assert await connector.list_datasets_structured("key") == [{"id": "one", "name": "display", "description": "", "embedding_model": ""}]


@pytest.mark.parametrize("identifier", ["", " ", "invalid", "a,b", "0" * 32])
async def test_invalid_selection_never_expands_into_the_catalog(identifier: str) -> None:
    connector, calls = _make_connector([])
    with pytest.raises(ToolError):
        await connector._resolve_retrieval_dataset_ids("key", [identifier])
    with pytest.raises(ToolError):
        await connector.list_datasets_structured("key", ids=[])
    with pytest.raises(ToolError):
        await connector.list_datasets_structured("key", id="a", ids=["b"])
    assert not calls


@pytest.mark.parametrize("body", [{"code": 109, "message": "denied"}, {"code": 0, "data": [], "total_datasets": 0}, {"code": 0, "data": [_dataset("foreign")], "total_datasets": 1}])
async def test_selection_rejects_missing_foreign_or_denied_without_fallback(body: dict) -> None:
    connector, calls = _make_connector([FakeResponse(body)])
    with pytest.raises(ToolError):
        await connector._resolve_retrieval_dataset_ids("key", ["a" * 32])
    assert len(calls) == 1 and calls[0]["params"]["ids"] == ["a" * 32]
