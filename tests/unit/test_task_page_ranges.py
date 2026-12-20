"""Task boundaries retain every selected PDF page."""

from copy import deepcopy
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.orm import Session

from api.db import FileType
from api.db.joint_services import tenant_model_service
from api.db.services import task_service
from common.constants import MAXIMUM_TASK_PAGE_NUMBER


def _queued_pdf_ranges(
    monkeypatch: pytest.MonkeyPatch,
    *,
    page_count: int | None,
    selected_pages: list[tuple[int, int]] | None = None,
    parser_id: str = "naive",
    config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    monkeypatch.setattr(task_service.PdfParser, "total_page_number", lambda _name, _blob: page_count)
    monkeypatch.setattr(
        task_service,
        "settings",
        SimpleNamespace(STORAGE_IMPL=SimpleNamespace(get=lambda _bucket, _name: b"pdf"), get_svr_queue_name=lambda _priority: "test-queue"),
    )
    monkeypatch.setattr(task_service.DocumentService, "get_chunking_config", lambda _db, _doc_id: {"tenant_id": "tenant", "name": "kb", "kb_id": "kb"})
    monkeypatch.setattr(task_service.TaskService, "get_tasks", lambda _db, _doc_id: [])
    monkeypatch.setattr(task_service.DocumentService, "update_by_id", lambda *_args: None)
    monkeypatch.setattr(task_service.DocumentService, "begin2parse", lambda *_args: None)
    monkeypatch.setattr(task_service, "bulk_insert_into_db", lambda _db, _model, rows, _replace: tasks.extend(deepcopy(rows)))
    monkeypatch.setattr(task_service, "REDIS_CONN", SimpleNamespace(queue_product=lambda *_args, **_kwargs: True))

    parser_config = {"layout_recognize": "DeepDOC", **(config or {})}
    if selected_pages is not None:
        parser_config["pages"] = selected_pages
    document = {"id": "doc", "name": "document.pdf", "type": FileType.PDF.value, "parser_id": parser_id, "parser_config": parser_config}
    with Session() as db:
        task_service.queue_tasks(db, document, "bucket", "document.pdf", 0)
    return tasks


def test_default_task_ranges_reach_page_302(monkeypatch: Any) -> None:
    tasks = _queued_pdf_ranges(monkeypatch, page_count=302)
    assert tasks[0]["from_page"] == 0
    assert tasks[-1]["from_page"] == 300
    assert tasks[-1]["to_page"] == 302
    assert all(task["to_page"] - task["from_page"] <= 12 for task in tasks)


def test_explicit_page_range_and_short_document(monkeypatch: Any) -> None:
    selected = _queued_pdf_ranges(monkeypatch, page_count=302, selected_pages=[(301, 303)])
    assert [(task["from_page"], task["to_page"]) for task in selected] == [(300, 302)]

    short = _queued_pdf_ranges(monkeypatch, page_count=2)
    assert [(task["from_page"], task["to_page"]) for task in short] == [(0, 2)]


def test_non_page_task_default_uses_distinct_marker() -> None:
    assert task_service.Task.__table__.c.to_page.default.arg == MAXIMUM_TASK_PAGE_NUMBER


@pytest.mark.parametrize(
    ("parser_id", "config", "sizes"),
    [
        ("naive", {"layout_recognize": "Plain Text"}, [12, 12, 1]),
        ("naive", {"layout_recognize": "Docling", "task_page_size": 9}, [9, 9, 7]),
        ("paper", {"layout_recognize": "PaddleOCR"}, [22, 3]),
        ("one", {"layout_recognize": "Plain Text", "task_page_size": 2}, [25]),
        ("knowledge_graph", {"layout_recognize": "OpenDataLoader"}, [25]),
        ("naive", {"layout_recognize": "Plain Text", "toc_extraction": True}, [25]),
    ],
)
def test_pdf_pagination_preserves_whole_document_modes(monkeypatch: pytest.MonkeyPatch, parser_id: str, config: dict[str, Any], sizes: list[int]) -> None:
    tasks = _queued_pdf_ranges(monkeypatch, page_count=25, parser_id=parser_id, config=config)
    assert [page for task in tasks for page in range(task["from_page"], task["to_page"])] == list(range(25))
    assert [task["to_page"] - task["from_page"] for task in tasks] == sizes


def test_resume_uses_entire_input_even_when_page_ranges_are_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    tasks = _queued_pdf_ranges(monkeypatch, page_count=25, parser_id="resume", selected_pages=[(2, 4), (8, 9)])
    assert [(task["from_page"], task["to_page"]) for task in tasks] == [(0, 25)]


@pytest.mark.parametrize("reference", ["MinerU", "ab" * 16])
def test_mineru_queues_one_native_range_for_disjoint_pages(monkeypatch: pytest.MonkeyPatch, reference: str) -> None:
    def resolve(_db: Session, tenant: str, model: str) -> tuple[str, str]:
        assert tenant == "tenant" and model == reference
        return "MinerU", model

    monkeypatch.setattr(tenant_model_service, "resolve_parser_reference", resolve)
    tasks = _queued_pdf_ranges(monkeypatch, page_count=25, selected_pages=[(8, 11), (2, 4)], config={"layout_recognize": reference, "task_page_size": 2})
    assert [(task["from_page"], task["to_page"]) for task in tasks] == [(1, 10)]


@pytest.mark.parametrize("count", [None, 0, -1])
def test_failed_pdf_count_still_queues_one_task_and_honors_ranges(monkeypatch: pytest.MonkeyPatch, count: int | None) -> None:
    tasks = _queued_pdf_ranges(monkeypatch, page_count=count)
    assert [(task["from_page"], task["to_page"]) for task in tasks] == [(0, MAXIMUM_TASK_PAGE_NUMBER)]
    tasks = _queued_pdf_ranges(monkeypatch, page_count=count, selected_pages=[(4, 55)])
    assert [(task["from_page"], task["to_page"]) for task in tasks] == [(3, 54)]


def test_page_count_with_compressed_pdf_page_objects() -> None:
    import struct
    import zlib

    pdf = bytearray(b"%PDF-1.5\n")
    catalog = len(pdf)
    pdf.extend(b"1 0 obj\n<</Type/Catalog/Pages 2 0 R>>\nendobj\n")
    pages = len(pdf)
    pdf.extend(b"2 0 obj\n<</Type/Pages/Count 2/Kids[3 0 R 4 0 R]/MediaBox[0 0 100 100]>>\nendobj\n")
    stream = len(pdf)
    page = b"<</Type/Page/Parent 2 0 R/Resources<<>>>>\n"
    header = f"3 0 4 {len(page)} ".encode()
    compressed = zlib.compress(header + page * 2)
    pdf.extend(f"5 0 obj\n<</Type/ObjStm/N 2/First {len(header)}/Length {len(compressed)}/Filter/FlateDecode>>\nstream\n".encode())
    pdf.extend(compressed + b"\nendstream\nendobj\n")
    xref = len(pdf)
    entries = [(0, 0, 65535), (1, catalog, 0), (1, pages, 0), (2, 5, 0), (2, 5, 1), (1, stream, 0), (1, xref, 0)]
    table = b"".join(struct.pack(">BIH", *entry) for entry in entries)
    pdf.extend(f"6 0 obj\n<</Type/XRef/Size 7/Root 1 0 R/W[1 4 2]/Length {len(table)}>>\nstream\n".encode())
    pdf.extend(table + f"\nendstream\nendobj\nstartxref\n{xref}\n%%EOF\n".encode())
    assert task_service.PdfParser.total_page_number("compressed.pdf", bytes(pdf)) == 2
