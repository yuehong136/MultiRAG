"""The pilot as its configuration builds it, and a signed-in page in front of it."""

from __future__ import annotations

import asyncio
import base64
import json
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import uvicorn
from sqlalchemy.ext.asyncio import AsyncSession

from api.apps import create_session_token
from api.db import db_models
from api.db.db_models import User
from api.run_platform import assembly, live
from api.run_platform.commands import ROOT
from api.run_platform.execution import Sessions
from api.utils.web_session import new_session_marker
from common.app_config import RedisConfig, RunPlatformConfig
from tests.support.run_bench import Bench

NOWHERE = {"host": "127.0.0.1:9"}


class Page:
    """One signed-in person in front of the assembled pilot."""

    def __init__(self, client: httpx.AsyncClient, token: str) -> None:
        self.client, self.token = client, token

    def headers(self, **more: str) -> dict[str, str]:
        given = {"Authorization": "Bearer " + self.token, "Sec-Fetch-Site": "same-origin"}
        return given | {name.replace("_", "-"): value for name, value in more.items()}

    async def send(self, method: str, path: str, body: Any = None, **headers: str) -> httpx.Response:
        return await self.client.request(method, ROOT + path, json=body, headers=self.headers(**headers))

    async def read(self, path: str) -> Any:
        answer = await self.send("GET", path)
        assert answer.status_code == 200, answer.text
        return answer.json()

    async def reserve(self, target: dict[str, Any], text: str = "hello") -> tuple[str, dict[str, Any]]:
        binding = {"operation": "message", "target": target, "history_revision": 0}
        key = (await self.register(binding)).json()["request_key"]
        return key, binding | {"input": {"parts": [{"type": "text", "text": text}]}}

    async def register(self, binding: dict[str, Any]) -> httpx.Response:
        ticket = await self.send("POST", "/reservation-tickets")
        return await self.send("POST", "/request-keys", binding, Idempotency_Key=ticket.json()["reservation"]) if ticket.is_success else ticket

    async def create(self, target: dict[str, Any], text: str = "hello") -> httpx.Response:
        key, body = await self.reserve(target, text)
        return await self.send("POST", "", body, Idempotency_Key=key)

    @asynccontextmanager
    async def follow(self, run_id: str, query: str = "", **headers: str) -> AsyncIterator[Following]:
        async with self.client.stream("GET", f"{ROOT}/{run_id}/stream{query}", headers=self.headers(**headers)) as response:
            yield Following(response)


class Following:
    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        self.comments = 0
        self._parts = response.aiter_text()
        self._text = ""

    async def next(self) -> dict[str, Any] | None:
        """The next event, or None after the server has ended the stream properly."""
        while True:
            while "\n\n" in self._text:
                block, self._text = self._text.split("\n\n", 1)
                if block.startswith(":"):
                    self.comments += 1
                    continue
                number, kind, data = block.split("\n")
                event: dict[str, Any] = json.loads(data.removeprefix("data: "))
                assert (number, kind) == (f"id: {event['seq']}", f"event: {event['type']}")
                return event
            try:
                self._text += await anext(self._parts)
            except StopAsyncIteration:
                assert not self._text
                return None

    async def rest(self) -> list[dict[str, Any]]:
        found = []
        while (event := await self.next()) is not None:
            found.append(event)
        return found


def signed_in(b: Bench) -> str:
    marker = new_session_marker()
    b.update(User, User.id == b.owner, access_token=marker)
    return create_session_token(b.owner, marker=marker)


def pilot(b: Bench, monkeypatch: pytest.MonkeyPatch, sessions: Sessions, *, redis: dict[str, Any] | None = None, tempo: dict[str, Any] | None = None, **changes: Any) -> Any:
    """What the main application would mount with this configuration."""
    secret = base64.urlsafe_b64encode(b"\1" * 32).decode()
    given = {"enabled": True, "generation": b.generation, "active_key_id": "k1", "keyring": {"k1": secret}} | changes
    settings = SimpleNamespace(run_platform=RunPlatformConfig.model_validate(given), redis=RedisConfig(**(redis or NOWHERE)))
    monkeypatch.setattr(assembly, "get_app_config", lambda: settings)
    monkeypatch.setattr(db_models, "async_session_factory", sessions)
    if tempo:
        monkeypatch.setattr(live, "Tempo", partial(live.Tempo, **tempo))
    app: Any = assembly.create_pilot()

    async def session() -> AsyncIterator[AsyncSession]:
        async with sessions() as db:
            yield db

    app.dependency_overrides[db_models.get_async_db] = session
    return app


def page(b: Bench, monkeypatch: pytest.MonkeyPatch, use: Callable[[Page], Awaitable[None]], **changes: Any) -> None:
    """Without a server. Every answer arrives in one piece."""
    token = signed_in(b)

    async def work(sessions: Sessions) -> None:
        app = pilot(b, monkeypatch, sessions, **changes)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://pilot") as client:
            await use(Page(client, token))

    b.hosted(work)


@asynccontextmanager
async def serving(app: Any) -> AsyncIterator[tuple[str, uvicorn.Server, asyncio.Task[None]]]:
    """A real server in this loop, which stops as a process would after a signal."""
    place = socket.create_server(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning"))
    task = asyncio.create_task(server.serve(sockets=[place]))
    try:
        for _ in range(1000):
            if server.started:
                break
            await asyncio.sleep(0.01)
        yield f"http://127.0.0.1:{place.getsockname()[1]}", server, task
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 20)
