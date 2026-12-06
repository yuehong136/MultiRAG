"""Real worker processes against an owned smart-bot gateway, control API, SQL and Redis."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from aiohttp import WSMsgType, web
from fastapi import Depends, FastAPI, Request, Response
from redis.asyncio import Redis

from api.channel_execution.dependencies import require_channel_workload
from api.channel_execution.models import WorkloadIdentity
from api.channel_runtime.schemas import WECOM_WS_CREDENTIAL_REJECTED, WECOM_WS_DISPLACED, WORKER_EXIT_WAIT_FOR_UPDATE
from api.channel_runtime.tokens import derive_binding_workload_token
from api.channels import supervisor
from api.channels.runtime_client import ChannelRuntimeClient
from api.channels.state_store import RedisChannelStateStore, binding_conversation_key
from common.app_config import load_app_config
from tests.support.channel_provider_http import channel_provider_http
from tests.support.database import scratch_database


async def test_wecom_worker_exit_reconcile_and_connection_reports(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []

    def mount_target(app: FastAPI) -> None:
        from api.apps.restful_apis.system_api import ping

        app.add_api_route("/api/v1/system/ping", ping)

        @app.post("/api/v1/internal/channel-bindings/{binding_id}/executions")
        async def answer(binding_id: str, request: Request, workload: WorkloadIdentity = Depends(require_channel_workload)) -> Response:
            assert workload.binding_id == binding_id
            body = await request.json()
            calls.append(body["message"]["content"])
            event = {"event": "message_completed", "session_id": "scratch-session", "content": "answer from the bound target"}
            return Response(f"data:{json.dumps(event)}\n\ndata:[DONE]\n\n", media_type="text/event-stream")

    sockets: asyncio.Queue[web.WebSocketResponse] = asyncio.Queue()
    replies: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    attempts: list[bool] = []

    async def gateway(request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        sub = await ws.receive_json()
        authorized = sub["body"]["secret"] == "correct-fixture"
        attempts.append(authorized)
        await ws.send_json({"headers": sub["headers"], "errcode": 0 if authorized else 853000})
        if authorized:
            sockets.put_nowait(ws)
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                frame = msg.json()
                replies.put_nowait(frame)
                await ws.send_json({"headers": frame["headers"], "errcode": 0})
        return ws

    app = web.Application()
    app.router.add_get("/", gateway)
    runner = web.AppRunner(app, shutdown_timeout=1)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    url = f"ws://127.0.0.1:{runner.addresses[0][1]}"
    spawn = asyncio.create_subprocess_exec
    processes: list[asyncio.subprocess.Process] = []

    async def local_worker(executable: str, flag: str, module: str, *args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        assert (flag, module) == ("-m", "api.channels.worker")
        # Only the provider origin is substituted. The CLI, derived child token,
        # private runtime HTTP, leader lease and exit status use production code.
        bootstrap = f"from api.channels.wecom import channel; channel.WECOM_WS_URL={url!r}; from api.channels.worker import main; raise SystemExit(main())"
        proc = await spawn(executable, "-c", bootstrap, *args, **kwargs)
        processes.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", local_worker)
    try:
        with scratch_database(tmp_path) as engine, channel_provider_http(engine, tmp_path, configure=mount_target) as env:
            monkeypatch.setenv("MULTIRAG_CHANNELS__CONTROL__INTERNAL_API_TOKEN", env["master_token"])
            monkeypatch.setenv("MULTIRAG_CHANNELS__CONTROL__RUNTIME_API_BASE_URL", env["base"])
            monkeypatch.setattr(supervisor, "get_app_config", load_app_config)
            journal = env["journal"]

            def reconciler() -> supervisor.ChannelRuntimeSupervisor:
                client = ChannelRuntimeClient(base_url=env["base"], api_token=env["master_token"], runner_id="test-supervisor")
                return supervisor.ChannelRuntimeSupervisor(client=client, process_factory=supervisor._spawn_worker, reconcile_interval_seconds=1.0)

            instance = reconciler()
            async with httpx.AsyncClient(base_url=env["base"] + "/api/v1/", headers={"Authorization": "Bearer " + env["tokens"]["owner"]}) as api, Redis(**env["redis"]) as redis:
                config = {"credential": {"connection_type": "websocket", "bot_id": "test-bot", "secret": "bad-fixture"}}
                binding = {"target_type": "multirag.dialog", "target_id": env["dialogs"]["owner"], "enabled": True}
                created = (await api.post("chat-channels", json={"name": "lifecycle", "channel": "wecom", "config": config, "binding": binding})).json()["data"]
                channel_id, binding_id = created["id"], created["binding"]["id"]
                path = "chat-channels/" + channel_id
                state = RedisChannelStateStore(redis, scope=("binding", binding_id))
                keys = [state._leader_key("wecom"), state._message_key("event-1"), state._session_key(binding_conversation_key(binding_id, "wecom", "user", "user"))]
                for key in keys:
                    journal.event("reserve-redis-key", key=key, binding=binding_id)

                async def observe(expected: str, code: str | None = None) -> dict[str, Any]:
                    async with asyncio.timeout(12):
                        while True:
                            record = (await api.get(path + "/runtime")).json()["data"]
                            if record["state"] == expected and record["last_error_code"] == code:
                                journal.event("runtime-readback", state=expected, generation=record["observed_generation"], error_code=code, connected_at=record["connected_at"])
                                return record
                            await asyncio.sleep(0.05)

                async def terminal(code: str, generation: int) -> None:
                    rc = await asyncio.wait_for(processes[-1].wait(), 60)
                    journal.event("worker-exit", pid=processes[-1].pid, generation=generation, exit=rc)
                    assert rc == WORKER_EXIT_WAIT_FOR_UPDATE
                    await observe("error", code)
                    headers = {
                        "Authorization": "Bearer " + derive_binding_workload_token(env["master_token"], binding_id=binding_id, generation=generation),
                        "X-Channel-Binding-Generation": str(generation),
                    }
                    private = "internal/channel-bindings/" + binding_id
                    assert (await api.put(private + "/runtime-status", headers=headers, json={"state": "connected", "observed_generation": generation})).status_code == 409
                    assert (await api.get(private + "/runtime-config", headers=headers)).status_code == 409
                    count = len(processes)
                    await instance.reconcile()
                    assert len(processes) == count and not instance._running

                try:
                    await instance.reconcile()
                    await terminal(WECOM_WS_CREDENTIAL_REJECTED, 1)
                    await instance.close()
                    instance = reconciler()
                    await instance.reconcile()
                    assert len(processes) == 1 and attempts == [False]

                    patch = await api.patch(path, json={"config": {"credential": {"secret": "correct-fixture"}}})
                    assert patch.json()["data"]["binding"]["generation"] == 2
                    await instance.reconcile()
                    first = await asyncio.wait_for(sockets.get(), 60)
                    first_report = await observe("connected")
                    await first.close()
                    assert (await observe("starting"))["connected_at"] is None
                    second = await asyncio.wait_for(sockets.get(), 10)
                    next_report = await observe("connected")
                    assert next_report["connected_at"] != first_report["connected_at"] and len(processes) == 2
                    await second.send_json(
                        {"cmd": "aibot_msg_callback", "headers": {"req_id": "event-1"}, "body": {"msgtype": "text", "from": {"userid": "user"}, "text": {"content": "hello after reconnect"}}}
                    )
                    reply = await asyncio.wait_for(replies.get(), 8)
                    assert calls == ["hello after reconnect"]
                    assert reply["cmd"] == "aibot_send_msg" and reply["body"] == {"chatid": "user", "msgtype": "markdown", "markdown": {"content": "answer from the bound target"}}
                    journal.event("message-readback", request=calls[0], reply=reply["body"])
                    await second.send_json({"cmd": "aibot_event_callback", "body": {"event": {"eventtype": "disconnected_event"}}})
                    await terminal(WECOM_WS_DISPLACED, 2)
                    await instance.close()
                    instance = reconciler()
                    await instance.reconcile()
                    assert len(processes) == 2 and attempts == [False, True, True]

                    assert (await api.post(path + "/disable")).json()["retcode"] == 0
                    assert (await api.post(path + "/enable")).json()["data"]["binding"]["generation"] == 4
                    await instance.reconcile()
                    await asyncio.wait_for(sockets.get(), 60)
                    assert (await observe("connected"))["observed_generation"] == 4
                    assert attempts == [False, True, True, True] and len(processes) == 3
                finally:
                    await instance.close()
                    await api.delete(path)
                    await redis.delete(*keys)
                    assert await redis.exists(*keys) == 0
                    journal.event("cleanup-readback", pids=[p.pid for p in processes], exits=[p.returncode for p in processes], redis_keys_absent=True)
                    assert all(p.returncode is not None for p in processes)
    finally:
        await runner.cleanup()
