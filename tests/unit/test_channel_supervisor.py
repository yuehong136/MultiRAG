from __future__ import annotations

import asyncio
import logging
import signal
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

from api.channel_runtime.schemas import WORKER_EXIT_WAIT_FOR_UPDATE, DesiredRuntime
from api.channel_runtime.tokens import derive_binding_workload_token
from api.channels import supervisor as supervisor_module
from api.channels.runtime_client import ChannelRuntimeClientError
from api.channels.supervisor import ChannelRuntimeSupervisor


class _FakeRuntimeClient:
    def __init__(
        self,
        responses: list[list[DesiredRuntime] | Exception] | None = None,
        *,
        on_call: Callable[[int], None] | None = None,
    ) -> None:
        self.responses = responses or []
        self.on_call = on_call
        self.calls = 0
        self.closed = False

    async def list_desired(self) -> list[DesiredRuntime]:
        self.calls += 1
        if self.on_call is not None:
            self.on_call(self.calls)
        response = self.responses.pop(0) if self.responses else []
        if isinstance(response, Exception):
            raise response
        return response

    async def close(self) -> None:
        self.closed = True


class _FakeProcess:
    def __init__(self, *, returncode: int | None = None) -> None:
        self.returncode = returncode
        self.terminated = False
        self.killed = False
        self.wait_calls = 0

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        self.wait_calls += 1
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


def _desired(binding_id: str, *, generation: int = 1) -> DesiredRuntime:
    return DesiredRuntime(binding_id=binding_id, provider="feishu", generation=generation)


def _supervisor(
    client: _FakeRuntimeClient,
    factory: Callable[[DesiredRuntime], Awaitable[Any]],
    *,
    interval: float = 0.01,
) -> ChannelRuntimeSupervisor:
    return ChannelRuntimeSupervisor(
        client=client,
        process_factory=factory,
        reconcile_interval_seconds=interval,
    )


@pytest.mark.asyncio
async def test_run_survives_temporary_control_plane_failure() -> None:
    stop_event = asyncio.Event()
    client = _FakeRuntimeClient(
        [ChannelRuntimeClientError("RUNTIME_API_TIMEOUT"), []],
        on_call=lambda calls: stop_event.set() if calls == 2 else None,
    )

    async def factory(_item: DesiredRuntime) -> _FakeProcess:
        pytest.fail("no worker should be started")

    await _supervisor(client, factory).run(stop_event)

    assert client.calls == 2
    assert client.closed is True


@pytest.mark.asyncio
async def test_spawn_failure_isolated_from_other_bindings(caplog: pytest.LogCaptureFixture) -> None:
    failed_id = "private-binding-one"
    healthy_id = "private-binding-two"
    client = _FakeRuntimeClient([[_desired(failed_id), _desired(healthy_id)]])
    healthy_process = _FakeProcess()
    started: list[str] = []

    async def factory(item: DesiredRuntime) -> _FakeProcess:
        started.append(item.binding_id)
        if item.binding_id == failed_id:
            raise OSError("sensitive operating-system detail")
        return healthy_process

    instance = _supervisor(client, factory)
    with caplog.at_level(logging.INFO):
        await instance.reconcile()

    assert started == [failed_id, healthy_id]
    assert list(instance._running) == [healthy_id]
    assert failed_id not in caplog.text
    assert healthy_id not in caplog.text
    await instance.close()


@pytest.mark.asyncio
async def test_generation_change_stops_then_restarts_worker() -> None:
    binding_id = "generation-binding"
    first = _FakeProcess()
    second = _FakeProcess()
    processes = iter((first, second))
    client = _FakeRuntimeClient(
        [
            [_desired(binding_id, generation=1)],
            [_desired(binding_id, generation=2)],
        ]
    )

    async def factory(_item: DesiredRuntime) -> _FakeProcess:
        return next(processes)

    instance = _supervisor(client, factory)
    await instance.reconcile()
    await instance.reconcile()

    assert first.terminated is True
    assert instance._running[binding_id].process is second
    assert instance._running[binding_id].generation == 2
    await instance.close()


@pytest.mark.asyncio
async def test_removed_or_disabled_binding_stops_worker() -> None:
    binding_id = "disabled-binding"
    process = _FakeProcess()
    client = _FakeRuntimeClient([[_desired(binding_id)], []])

    async def factory(_item: DesiredRuntime) -> _FakeProcess:
        return process

    instance = _supervisor(client, factory)
    await instance.reconcile()
    await instance.reconcile()

    assert process.terminated is True
    assert instance._running == {}
    await instance.close()


@pytest.mark.asyncio
async def test_exited_worker_uses_generation_scoped_exponential_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    binding_id = "crashing-binding"
    clock = [100.0]
    monkeypatch.setattr(supervisor_module.time, "monotonic", lambda: clock[0])
    desired = _desired(binding_id)
    client = _FakeRuntimeClient([[desired], [desired], [desired], [desired], [desired]])
    spawned: list[_FakeProcess] = []

    async def factory(_item: DesiredRuntime) -> _FakeProcess:
        process = _FakeProcess()
        spawned.append(process)
        return process

    instance = _supervisor(client, factory)
    await instance.reconcile()
    spawned[0].returncode = 1

    await instance.reconcile()
    assert len(spawned) == 1
    assert instance._failures[(binding_id, 1)] == (1, 102.0)

    clock[0] = 102.0
    await instance.reconcile()
    assert len(spawned) == 2
    spawned[1].returncode = 1

    await instance.reconcile()
    assert len(spawned) == 2
    assert instance._failures[(binding_id, 1)] == (2, 106.0)

    clock[0] = 106.0
    await instance.reconcile()
    assert len(spawned) == 3
    await instance.close()


async def test_terminal_exit_holds_generation_even_when_control_report_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [10.0]
    monkeypatch.setattr(supervisor_module.time, "monotonic", lambda: clock[0])
    desired = _desired("binding")
    next_generation = _desired("binding", generation=2)
    client = _FakeRuntimeClient([[desired], [desired], [desired], [next_generation]])
    spawned: list[_FakeProcess] = []

    async def factory(_item: DesiredRuntime) -> _FakeProcess:
        proc = _FakeProcess()
        spawned.append(proc)
        return proc

    instance = _supervisor(client, factory)
    await instance.reconcile()
    spawned[0].returncode = WORKER_EXIT_WAIT_FOR_UPDATE
    await instance.reconcile()
    clock[0] += 3600
    await instance.reconcile()
    assert len(spawned) == 1
    await instance.reconcile()
    assert len(spawned) == 2 and instance._running["binding"].generation == 2
    await instance.close()


@pytest.mark.asyncio
async def test_failed_stop_does_not_start_replacement_or_lose_worker() -> None:
    class _UnstoppableProcess(_FakeProcess):
        def terminate(self) -> None:
            raise PermissionError("private process detail")

    binding_id = "unstoppable-binding"
    process = _UnstoppableProcess()
    client = _FakeRuntimeClient(
        [
            [_desired(binding_id, generation=1)],
            [_desired(binding_id, generation=2)],
        ]
    )
    starts = 0

    async def factory(_item: DesiredRuntime) -> _FakeProcess:
        nonlocal starts
        starts += 1
        return process

    instance = _supervisor(client, factory)
    await instance.reconcile()
    await instance.reconcile()

    assert starts == 1
    assert instance._running[binding_id].generation == 1


@pytest.mark.asyncio
async def test_spawn_worker_removes_master_and_demo_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WHATSAPP_GATEWAY_TOKEN", "gateway-key")
    monkeypatch.setenv("MULTIRAG_CHANNELS__CONTROL__SECRET_ENCRYPTION_KEY", "master-key")
    monkeypatch.setenv("MULTIRAG_CHANNELS__FEISHU__APP_SECRET", "app-secret")
    monkeypatch.setenv("MULTIRAG_CHANNELS__FEISHU__AGENT_API_TOKEN", "agent-token")
    monkeypatch.setenv("MULTIRAG_CHANNELS__FEISHU__ENABLED", "true")
    master_token = "m" * 48
    monkeypatch.setattr(
        supervisor_module,
        "get_app_config",
        lambda: SimpleNamespace(channels=SimpleNamespace(control=SimpleNamespace(internal_api_token=SecretStr(master_token)))),
    )
    captured: dict[str, Any] = {}
    process = _FakeProcess()

    async def fake_spawn(*args: str, **kwargs: Any) -> _FakeProcess:
        captured["args"] = args
        captured.update(kwargs)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
    item = _desired("managed-binding")

    assert await supervisor_module._spawn_worker(item) is process

    child_env = captured["env"]
    assert "WHATSAPP_GATEWAY_TOKEN" not in child_env
    assert "MULTIRAG_CHANNELS__CONTROL__SECRET_ENCRYPTION_KEY" not in child_env
    assert "MULTIRAG_CHANNELS__FEISHU__APP_SECRET" not in child_env
    assert "MULTIRAG_CHANNELS__FEISHU__AGENT_API_TOKEN" not in child_env
    assert child_env["MULTIRAG_CHANNELS__FEISHU__ENABLED"] == "false"
    assert child_env["MULTIRAG_CHANNELS__CONTROL__INTERNAL_API_TOKEN"] == derive_binding_workload_token(
        master_token,
        binding_id="managed-binding",
        generation=1,
    )
    assert child_env["MULTIRAG_CHANNELS__CONTROL__INTERNAL_API_TOKEN"] != master_token
    assert "managed-binding" in captured["args"]
    assert captured["args"][-2:] == ("--binding-generation", "1")


@pytest.mark.asyncio
async def test_run_supervisor_normalizes_configured_integer_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    class _Client:
        def __init__(self, **kwargs: Any) -> None:
            captured["client"] = kwargs

    class _Supervisor:
        def __init__(self, **kwargs: Any) -> None:
            captured["supervisor"] = kwargs

        async def run(self, _stop_event: asyncio.Event) -> None:
            return None

    monkeypatch.setattr(
        supervisor_module,
        "get_app_config",
        lambda: SimpleNamespace(
            channels=SimpleNamespace(
                control=SimpleNamespace(
                    runtime_api_base_url="http://127.0.0.1:8123",
                    internal_api_token=SecretStr("t" * 32),
                    reconcile_interval_seconds=10,
                )
            )
        ),
    )
    monkeypatch.setattr(supervisor_module, "ChannelRuntimeClient", _Client)
    monkeypatch.setattr(supervisor_module, "ChannelRuntimeSupervisor", _Supervisor)
    monkeypatch.setattr(supervisor_module, "_install_signal_handlers", lambda _event: None)

    await supervisor_module._run_supervisor()

    assert captured["supervisor"]["reconcile_interval_seconds"] == 10.0


@pytest.mark.asyncio
async def test_signal_handlers_use_event_loop_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    event = asyncio.Event()
    callbacks: dict[signal.Signals, Callable[[], None]] = {}

    class _Loop:
        def add_signal_handler(self, sig: signal.Signals, callback: Callable[[], None]) -> None:
            callbacks[sig] = callback

    monkeypatch.setattr(asyncio, "get_running_loop", lambda: _Loop())
    supervisor_module._install_signal_handlers(event)

    assert set(callbacks) == {signal.SIGINT, signal.SIGTERM}
    callbacks[signal.SIGTERM]()
    assert event.is_set()


@pytest.mark.asyncio
async def test_signal_handlers_fall_back_on_windows_style_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    event = asyncio.Event()
    registered: dict[signal.Signals, Callable[..., None]] = {}

    class _Loop:
        def add_signal_handler(self, _sig: signal.Signals, _callback: Callable[[], None]) -> None:
            raise NotImplementedError

        def call_soon_threadsafe(self, callback: Callable[[], None]) -> None:
            callback()

    monkeypatch.setattr(asyncio, "get_running_loop", lambda: _Loop())
    monkeypatch.setattr(signal, "signal", lambda sig, callback: registered.setdefault(sig, callback))
    supervisor_module._install_signal_handlers(event)

    assert set(registered) == {signal.SIGINT, signal.SIGTERM}
    registered[signal.SIGINT](signal.SIGINT, None)
    assert event.is_set()


@pytest.mark.asyncio
async def test_stop_during_desired_read_never_starts_gateway_or_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    stop = asyncio.Event()
    client = _FakeRuntimeClient([[DesiredRuntime(binding_id="pending", provider="whatsapp", generation=1)]], on_call=lambda _: stop.set())
    gateway: list[bool] = []

    async def sync(enabled: bool) -> None:
        gateway.append(enabled)

    async def factory(_item: DesiredRuntime) -> _FakeProcess:
        pytest.fail("stop requested during reconcile")

    monkeypatch.setattr(supervisor_module, "sync_whatsapp_gateway", sync)
    await _supervisor(client, factory).run(stop)
    assert gateway == [False] and client.closed
