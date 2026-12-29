"""Concurrency, cancellation, and upload error contracts for browser-backed URLs."""

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import crawl4ai
import pytest
from fastapi.testclient import TestClient
from selenium.common.exceptions import TimeoutException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.apps.services.agent_file_auth import require_agent_upload_owner
from api.db.services.file_service import FileService
from api.utils import browser_fetch, web_utils
from api.utils.api_utils import async_runtime_upload_owner
from common.app_config import BrowserFetchConfig
from common.constants import RetCode


@pytest.fixture(autouse=True)
def one_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_fetch, "_slots", threading.BoundedSemaphore(1))
    monkeypatch.setattr(browser_fetch, "_limits", BrowserFetchConfig(concurrency=1, acquire_timeout=0, timeout=1))


async def test_capacity_shared_by_threads_and_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = Mock()
    monkeypatch.setattr(web_utils.webdriver, "Chrome", factory)
    async with browser_fetch.async_browser_fetch_slot():
        with pytest.raises(browser_fetch.BrowserFetchBusy):
            await asyncio.to_thread(web_utils.html2pdf, "https://example.test", install_driver=False)
        factory.assert_not_called()

    driver = factory.return_value
    driver.get.side_effect = TimeoutException()
    with pytest.raises(TimeoutException):
        await asyncio.to_thread(web_utils.html2pdf, "https://example.test", install_driver=False)
    driver.set_page_load_timeout.assert_called_once_with(1)
    driver.quit.assert_called_once_with()
    async with browser_fetch.async_browser_fetch_slot():
        pass


async def test_wait_can_be_cancelled_without_stranding_a_permit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_fetch._limits, "acquire_timeout", 5)
    entered = asyncio.Event()

    async def wait_for_slot() -> None:
        async with browser_fetch.async_browser_fetch_slot():
            entered.set()

    with browser_fetch.browser_fetch_slot():
        waiter = asyncio.create_task(wait_for_slot())
        await asyncio.sleep(0)
        assert not waiter.done()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not entered.is_set()

    await asyncio.wait_for(wait_for_slot(), timeout=1)
    assert entered.is_set()


@pytest.mark.parametrize("cancel", [True, False])
async def test_crawler_deadline_or_cancellation_closes_and_releases(async_db: AsyncSession, monkeypatch: pytest.MonkeyPatch, cancel: bool) -> None:
    entered = asyncio.Event()

    async def crawl(**_kwargs: object) -> None:
        entered.set()
        await asyncio.Event().wait()

    crawler = MagicMock()
    crawler.arun = AsyncMock(side_effect=crawl)
    crawler.__aexit__.return_value = False
    monkeypatch.setattr(crawl4ai, "AsyncWebCrawler", Mock(return_value=crawler))
    monkeypatch.setattr(FileService, "_resolve_safe_crawl_url", Mock(return_value=("https://example.test", {"example.test": "93.184.216.34"})))
    store = Mock()
    monkeypatch.setattr(FileService, "store_runtime_file", store)
    monkeypatch.setattr(browser_fetch._limits, "timeout", 5 if cancel else 0.25)
    task = asyncio.create_task(FileService.upload_info(async_db, "user", None, "https://example.test"))
    await asyncio.wait_for(entered.wait(), timeout=2)
    with pytest.raises(browser_fetch.BrowserFetchBusy), browser_fetch.browser_fetch_slot():
        pytest.fail("concurrent browser admitted")
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(browser_fetch.BrowserFetchError, match="timed out"):
            await task
    crawler.__aexit__.assert_awaited_once()
    store.assert_not_called()
    with browser_fetch.browser_fetch_slot():
        pass


@pytest.mark.parametrize(
    ("endpoint", "code", "message"),
    [
        ("/api/v1/files/upload_info", "code", "message"),
        ("/api/v1/documents/upload", "code", "message"),
        ("/api/v1/agents/c1/upload", "retcode", "retmsg"),
    ],
)
def test_busy_runtime_upload_does_not_resolve_or_store(client: TestClient, monkeypatch: pytest.MonkeyPatch, endpoint: str, code: str, message: str) -> None:
    monkeypatch.setitem(client.app.dependency_overrides, async_runtime_upload_owner, lambda: "owner-unit")
    monkeypatch.setitem(client.app.dependency_overrides, require_agent_upload_owner, lambda: "owner-unit")
    resolve, store = Mock(), Mock()
    monkeypatch.setattr(FileService, "_resolve_safe_crawl_url", resolve)
    monkeypatch.setattr(FileService, "store_runtime_file", store)
    with browser_fetch.browser_fetch_slot():
        body = client.post(endpoint, params={"url": "https://example.test"}).json()
    assert body[code] == RetCode.SERVER_ERROR
    assert body[message] == str(browser_fetch.BrowserFetchBusy())
    resolve.assert_not_called()
    store.assert_not_called()


@pytest.mark.parametrize("error", [browser_fetch.BrowserFetchBusy(), RuntimeError("private-url-token")])
def test_web_crawl_maps_browser_errors_before_folder_creation(db: Session, monkeypatch: pytest.MonkeyPatch, error: Exception, caplog: pytest.LogCaptureFixture) -> None:
    from api.apps import document_app

    monkeypatch.setattr(document_app, "is_valid_url", Mock(return_value=True))
    monkeypatch.setattr(document_app.KnowledgebaseService, "get_by_id", Mock(return_value=SimpleNamespace(tenant_id="owner")))
    monkeypatch.setattr(document_app, "check_kb_team_permission", Mock(return_value=True))
    monkeypatch.setattr(document_app, "html2pdf", Mock(side_effect=error))
    folders = Mock()
    monkeypatch.setattr(FileService, "get_root_folder", folders)
    request = document_app.WebCrawlRequest(kb_id="kb", name="page", url="https://example.test")
    response = document_app.web_crawl(request, db, SimpleNamespace(id="owner"))
    message = str(error) if isinstance(error, browser_fetch.BrowserFetchBusy) else "Web document conversion failed."
    assert json.loads(response.body) == {"code": RetCode.SERVER_ERROR, "message": message, "data": False}
    assert "private-url-token" not in caplog.text
    folders.assert_not_called()
