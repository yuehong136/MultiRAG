"""Browser contracts without a browser, network, or database service."""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent.browser_runtime import BrowserModel, BrowserRun, Finish, Interact, Navigate, Upload, snapshot
from agent.component import browser as module
from agent.component.browser import Browser, BrowserParam


def node() -> Browser:
    param = BrowserParam()
    param.llm_id = "registered@OpenAI"
    obj = object.__new__(Browser)
    obj._param = param
    obj._id = "Browser:test"
    obj._canvas = SimpleNamespace(artifact_owner_id="actor", get_tenant_id=lambda: "tenant", _id="graph", is_canceled=lambda: False, get_variable_value=lambda value: [{"id": "a"}], dsl={})
    return obj


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_steps", True),
        ("max_steps", 1.2),
        ("max_steps", 0),
        ("headless", 0),
        ("persist_session", "false"),
        ("temperature", float("nan")),
        ("temperature", True),
        ("max_retries", -1),
        ("upload_sources", "x"),
        ("prompts", " "),
    ],
)
def test_invalid_params(field: str, value: Any) -> None:
    obj = node()
    setattr(obj._param, field, value)
    with pytest.raises(ValueError):
        obj._param.check()


def test_legal_false_zero_and_defaults() -> None:
    obj = node()
    obj._param.headless = False
    obj._param.persist_session = False
    assert obj._param.temperature == 0 and obj._param.check()
    assert obj._param.outputs["downloaded_files"]["type"] == "Array<Object>"


@pytest.mark.parametrize("candidate,expected", [("%2e%2e%2fsecret.txt", "secret.txt"), ("..\\secret.txt", "secret.txt"), ("..", ""), ("%00.txt", ""), ("/a/b.csv", "b.csv")])
def test_filename(candidate: str, expected: str) -> None:
    assert Browser._safe_url_filename(candidate) == expected


def test_observation_cannot_disclose_control_values_or_private_urls() -> None:
    items, refs, more = snapshot([{"ref": "e1", "role": "textbox", "text": "secret", "children": ["secret"]}, {"role": "link", "url": "https://example.org/?secret", "ref": "e2", "name": "Visit"}], 0)
    assert "secret" not in json.dumps(items)
    assert refs == {"e1", "e2"} and not more


async def test_reject_arbitrary_files_and_foreign_refs(tmp_path: Path) -> None:
    run = BrowserRun(SimpleNamespace(), [], tmp_path, Browser._safe_url_filename)
    page = SimpleNamespace(get_by_ref=lambda _ref: SimpleNamespace(), goto=AsyncMock())
    with pytest.raises(ValueError, match="element"):
        await run.act(page, Interact(ref="e2", action="click"), {"e1"}, False)
    with pytest.raises(ValueError, match="upload"):
        await run.act(page, Upload(ref="e1", file_index=0), {"e1"}, False)
    for uri in ["file:///etc/passwd", "data:text/plain,test", "javascript:void(0)", "https://user@host.invalid/"]:
        with pytest.raises(ValueError, match="navigation"):
            await run.act(page, Navigate(url=uri), set(), False)
    page.goto.assert_not_called()


async def test_only_explicit_success_is_returned(tmp_path: Path) -> None:
    page = SimpleNamespace(is_closed=lambda: False, aria_snapshot_json=AsyncMock(return_value=[]), url="about:blank", on=lambda *args: None)
    ctx = SimpleNamespace(pages=[page], on=lambda *args: None)
    run = BrowserRun(ctx, [], tmp_path, Browser._safe_url_filename)
    model = SimpleNamespace(client=lambda: AsyncMock(), choose=AsyncMock(return_value=Finish(success=False, text="secret")))
    with pytest.raises(RuntimeError, match="unsuccessful"):
        await run.run(model, "test", 1)
    model.choose.return_value = Finish(success=True, text="final")
    assert await run.run(model, "test", 1) == "final"


async def test_profile_isolates_actor_and_serializes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MULTIRAG_BROWSER_PROFILE_ROOT", str(tmp_path))
    first, second = node(), node()
    path = first._resolve_persistent_profile_dir()
    second._canvas.artifact_owner_id = "other"
    assert path != second._resolve_persistent_profile_dir()
    second._canvas.artifact_owner_id = "actor"
    acquired = asyncio.Event()

    async def competing() -> None:
        async with second._profile():
            acquired.set()

    async with first._profile() as profile:
        assert profile == path
        waiter = asyncio.create_task(competing())
        await asyncio.sleep(0.15)
        assert not acquired.is_set()
    await waiter
    assert acquired.is_set()
    await first.clear_persistent_profile()
    assert not path.exists()


async def test_ephemeral_profile_cleanup_on_cancel() -> None:
    obj = node()
    obj._param.persist_session = False
    with pytest.raises(asyncio.CancelledError):
        async with obj._profile() as profile:
            assert profile.exists()
            raise asyncio.CancelledError
    assert not profile.exists()


def test_download_symlink_rejected(tmp_path: Path) -> None:
    (tmp_path / "escape").symlink_to("/etc/hosts")
    with pytest.raises(ValueError, match="escapes"):
        Browser._download_payloads(str(tmp_path))


def test_url_refusal_has_zero_request_and_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    get = lambda *a, **kw: pytest.fail("denied URL made a request")
    monkeypatch.setattr(module.requests.Session, "get", get)
    with pytest.raises(ValueError, match="non-public"):
        node()._prepare_upload_url_file("http://127.0.0.1/secret", str(tmp_path))
    assert list(tmp_path.iterdir()) == []


def test_redirect_guard_and_response_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls, closes = [], []
    response = SimpleNamespace(status_code=302, headers={"Location": "http://private.test/a"}, close=lambda: closes.append(True))

    def guard(url: str) -> tuple[str, str]:
        calls.append(url)
        if "private.test" in url:
            raise ValueError("blocked redirect")
        return "public.test", "8.8.8.8"

    def get(session: Any, url: str, **kwargs: Any) -> Any:
        assert session.trust_env is False and kwargs["allow_redirects"] is False
        return response

    monkeypatch.setattr(module, "assert_url_is_safe", guard)
    monkeypatch.setattr(module.requests.Session, "get", get)
    with pytest.raises(ValueError, match="blocked redirect"):
        node()._prepare_upload_url_file("https://public.test/a", str(tmp_path))
    assert len(calls) == 2 and len(closes) == 1 and not list(tmp_path.iterdir())


async def test_foreign_file_denied_before_storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    obj = node()
    obj._param.upload_sources = ["foreign"]

    @asynccontextmanager
    async def db() -> Any:
        yield SimpleNamespace(scalar=AsyncMock(return_value=None))

    monkeypatch.setattr(module, "async_db_connection", db)
    with pytest.raises(PermissionError):
        await obj._prepare_upload_files(str(tmp_path))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("cancel", [False, True])
async def test_failure_and_cancellation_close_browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool) -> None:
    obj = node()
    monkeypatch.setattr(obj, "_build_browser_llm", AsyncMock(return_value=SimpleNamespace()))
    closed, started, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def session(*args: Any) -> Any:
        try:
            yield SimpleNamespace()
        finally:
            closed.set()

    async def run(*args: Any) -> str:
        started.set()
        try:
            if cancel:
                await asyncio.Event().wait()
            raise ValueError("controlled")
        finally:
            stopped.set()

    monkeypatch.setattr(module, "browser_context", session)
    monkeypatch.setattr(BrowserRun, "run", run)
    task = asyncio.create_task(obj._run_browser("task", str(tmp_path), [], tmp_path))
    await asyncio.wait_for(started.wait(), 2)
    if cancel:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else ValueError):
        await task
    assert closed.is_set() and stopped.is_set()


async def test_resolved_debug_inputs_and_output_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    obj = node()
    obj._param.persist_session = False
    obj._param.prompts = "Task: {sys.query}"
    obj._canvas.get_variable_value = lambda value: "saved value"
    prepare = AsyncMock(return_value=[])
    run = AsyncMock(return_value="reply")
    monkeypatch.setattr(obj, "_prepare_upload_files", prepare)
    monkeypatch.setattr(obj, "_run_browser", run)
    monkeypatch.setattr(obj, "_save_downloads", AsyncMock(return_value=[]))
    obj.set_output("_ERROR", "stale error")
    obj.set_output("downloaded_files", [{"file_id": "stale"}])
    fields = obj.get_input_form()
    assert fields["sys.query"]["type"] == "line"
    assert fields["prompts"] == {"type": "paragraph", "name": "Prompts", "optional": True}
    assert fields["upload_sources"] == {"type": "line", "name": "Upload sources", "optional": True}
    result = await obj._invoke_async(**{"sys.query": "debug override", "prompts": " ", "upload_sources": ""})
    assert result["content"] == "reply" and result["downloaded_files"] == [] and "_ERROR" not in result
    assert obj.get_input_value("sys.query") == "debug override"
    assert obj.get_input_value("prompts") == "Task: debug override"
    assert run.call_args.args[0] == "Task: debug override"
    assert prepare.call_args.kwargs["inputs"]["sys.query"] == "debug override"
    assert "upload_sources" not in prepare.call_args.kwargs["inputs"]
    await obj._invoke_async(prompts="Direct task", upload_sources="owned-id")
    assert run.call_args.args[0] == "Direct task"
    assert prepare.call_args.kwargs["inputs"]["upload_sources"] == "owned-id"
    assert obj._upload_values(["{Begin:x@files}"], inputs={"Begin:x@files": [{"id": "upload"}]}) == [{"id": "upload"}]


@pytest.mark.parametrize("capabilities,expected", [(["embedding", "chat"], "chat"), (["ocr", "image2text"], "image2text")])
async def test_browser_selects_supported_capability_independent_of_order(monkeypatch: pytest.MonkeyPatch, capabilities: list[str], expected: str) -> None:
    requested: list[str] = []

    async def run_sync(callback: Any) -> Any:
        return callback(SimpleNamespace())

    @asynccontextmanager
    async def db() -> Any:
        yield SimpleNamespace(run_sync=run_sync)

    def config(_db: Any, tenant: str, kind: str, reference: str) -> dict[str, Any]:
        requested.append(kind)
        assert tenant == "tenant" and reference == "registered@OpenAI"
        return {"llm_name": "raw-model", "llm_factory": "OpenAI", "api_key": "fixture", "api_base": "https://fixture.invalid/v1"}

    monkeypatch.setattr(module, "async_db_connection", db)
    monkeypatch.setattr(module, "resolve_model_type", lambda *_args: capabilities)
    monkeypatch.setattr(module, "get_model_config_by_type_and_name", config)
    result = await node()._build_browser_llm()
    assert requested == [expected] and result.model == "raw-model"
    assert result.protocol == "responses"


@pytest.mark.parametrize("value", [None, 0, False, "你好，世界", {"键": [0, False, None]}])
@pytest.mark.parametrize("override", [False, True], ids=["resolved", "debug-override"])
async def test_browser_run_log_preserves_resolved_value_types(monkeypatch: pytest.MonkeyPatch, value: Any, override: bool) -> None:
    from agent.canvas import Canvas

    obj = node()
    obj._param.persist_session = False
    obj._param.prompts = "Task: {sys.query}"
    obj._canvas.get_variable_value = lambda _reference: "stored" if override else value
    run = AsyncMock(return_value="reply")
    monkeypatch.setattr(obj, "_prepare_upload_files", AsyncMock(return_value=[]))
    monkeypatch.setattr(obj, "_run_browser", run)
    monkeypatch.setattr(obj, "_save_downloads", AsyncMock(return_value=[]))

    result = await obj.invoke_async(**({"sys.query": value} if override else {}))

    assert result["content"] == "reply" and "_ERROR" not in result
    assert obj.get_input_value("sys.query") == value
    assert type(obj.get_input_value("sys.query")) is type(value)
    expected_prompt = "Task: " + (str(value) if value is not None else "")
    assert obj.get_input_value("prompts") == expected_prompt
    assert run.call_args.args[0] == expected_prompt
    # node_finished serializes these values after the public invoke wrapper.
    canvas = object.__new__(Canvas)
    log_inputs = canvas.redact_sensitive_data(obj.get_input_values())
    assert json.loads(json.dumps(log_inputs, ensure_ascii=False)) == {"sys.query": value}


@pytest.mark.parametrize(
    ("endpoints", "expected_base_url"),
    [
        ({}, "https://api.deepseek.com/v1"),
        ({"api_base": "https://api-base.invalid/v1"}, "https://api-base.invalid/v1"),
        ({"base_url": "https://base-url.invalid/v1"}, "https://base-url.invalid/v1"),
        ({"api_base": "https://api-base.invalid/v1", "base_url": "https://base-url.invalid/v1"}, "https://api-base.invalid/v1"),
        ({"api_base": "", "base_url": "https://base-url.invalid/v1"}, "https://base-url.invalid/v1"),
        ({"api_base": None, "base_url": None}, "https://api.deepseek.com/v1"),
        ({"api_base": " ", "base_url": " https://custom.invalid/v1 "}, "https://custom.invalid/v1"),
        ({"llm_factory": " deepseek "}, "https://api.deepseek.com/v1"),
    ],
    ids=["factory-default", "api-base", "base-url", "api-base-priority", "empty-api-base", "null-endpoints", "trimmed", "factory-case"],
)
async def test_browser_llm_uses_registered_endpoint_with_real_sdk(monkeypatch: pytest.MonkeyPatch, endpoints: dict[str, str | None], expected_base_url: str) -> None:
    async def run_sync(callback: Any) -> Any:
        return callback(SimpleNamespace())

    @asynccontextmanager
    async def db() -> Any:
        yield SimpleNamespace(run_sync=run_sync)

    monkeypatch.setattr(module, "async_db_connection", db)
    monkeypatch.setattr(module, "resolve_model_type", lambda *_args: ["chat"])
    monkeypatch.setattr(
        module,
        "get_model_config_by_type_and_name",
        lambda *_args: {"llm_name": "deepseek-reasoner", "llm_factory": "DeepSeek", "api_key": "controlled-sdk-fixture", **endpoints},
    )

    llm = await node()._build_browser_llm()

    assert isinstance(llm, BrowserModel)
    assert llm.model == "deepseek-reasoner"
    assert llm.protocol == "chat_completions"
    assert llm.base_url == expected_base_url
    async with llm.client() as client:
        assert str(client.base_url).rstrip("/") == expected_base_url
    assert client.is_closed()
    assert llm.temperature == 0 and llm.max_retries == 0
