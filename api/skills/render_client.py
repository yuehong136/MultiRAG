"""The only transport from Studio to the operator-pinned media evaluator."""

import asyncio
import os
import stat
from pathlib import Path
from typing import Literal

import httpx2
from pydantic import TypeAdapter, ValidationError

from agent.sandbox.studio.journal import Receipt
from agent.sandbox.studio.protocol import LIMIT, MAX_REQUEST, MEDIA, Artifact, Launch, Provider, ProviderError

LIST = TypeAdapter(list[Receipt])


def trusted(target: str) -> bool:
    path = Path(target)
    if not path.is_absolute() or path.is_symlink() or path.parent.is_symlink():
        return False
    directory = path.parent.stat()
    file = path.stat()
    return directory.st_uid == file.st_uid == os.getuid() and stat.S_IMODE(directory.st_mode) == 0o700 and stat.S_ISSOCK(file.st_mode) and stat.S_IMODE(file.st_mode) == 0o600


class Client:
    def __init__(self, socket: str, image: str) -> None:
        self.socket = socket
        self.image = image

    async def _call(self, verb: Literal["GET", "POST"], path: str, body: bytes | None = None, media: str | None = None) -> bytes:
        if body and len(body) > MAX_REQUEST:
            raise ProviderError(413)
        limit = LIMIT if media else MAX_REQUEST
        try:
            async with asyncio.timeout(5):
                if not await asyncio.to_thread(trusted, self.socket):
                    raise ProviderError(503)
                connection = httpx2.AsyncHTTPTransport(uds=self.socket, trust_env=False, retries=0)
                async with httpx2.AsyncClient(transport=connection, trust_env=False, timeout=4, follow_redirects=False) as client:
                    headers = {"Accept-Encoding": "identity", "Content-Type": "application/json"}
                    async with client.stream(verb, "http://studio.local" + path, content=body, headers=headers) as response:
                        if response.status_code != 200:
                            raise ProviderError(response.status_code if response.status_code in {403, 404, 409, 410, 413, 422, 429} else 503)
                        if response.headers.get("content-type") != (media or "application/json") or response.headers.get("content-encoding"):
                            raise ProviderError(503)
                        data = bytearray()
                        async for chunk in response.aiter_raw():
                            if len(data) + len(chunk) > limit:
                                raise ProviderError(503)
                            data.extend(chunk)
                        return bytes(data)
        except (OSError, httpx2.HTTPError, ValueError) as exc:
            raise ProviderError(503) from exc

    async def profile(self) -> Provider:
        try:
            info = Provider.model_validate_json(await self._call("GET", "/profile"))
        except ValidationError:
            raise ProviderError(503) from None
        if info.environment.image != self.image:
            raise ProviderError(503)
        return info

    def _read(self, data: bytes, scope: str, rid: str) -> Receipt:
        try:
            job = Receipt.model_validate_json(data)
        except ValueError:
            raise ProviderError(503) from None
        if job.approval.scope != scope or job.approval.run_id != rid or job.environment.image != self.image:
            raise ProviderError(503)
        return job

    async def start(self, launch: Launch) -> Receipt:
        # A lost acknowledgement must lead to a read by the same ID, never a transport retry.
        raw = await self._call("POST", "/launch", launch.model_dump_json().encode())
        job = self._read(raw, launch.approval.scope, launch.approval.run_id)
        if job.approval != launch.approval:
            raise ProviderError(409)
        return job

    async def recent(self, scope: str) -> list[Receipt]:
        try:
            jobs = LIST.validate_json(await self._call("GET", f"/runs/{scope}"))
        except ValueError:
            raise ProviderError(503) from None
        if len(jobs) > 12 or any(item.approval.scope != scope or item.environment.image != self.image for item in jobs):
            raise ProviderError(503)
        return jobs

    async def read(self, scope: str, rid: str, *, cancel: bool = False) -> Receipt:
        path = f"/runs/{scope}/{rid}"
        data = await self._call("POST", path + "/cancel") if cancel else await self._call("GET", path)
        return self._read(data, scope, rid)

    async def content(self, job: Receipt) -> bytes:
        auth = job.approval
        if not job.artifact or job.environment.image != self.image:
            raise ProviderError(409)
        data = await self._call("GET", f"/runs/{auth.scope}/{auth.run_id}/media", media=MEDIA[auth.case.profile])
        if Artifact.of(data) != job.artifact:
            raise ProviderError(410)
        return data
