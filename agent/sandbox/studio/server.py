"""Small private transport. The only public HTTP entrypoints live in the authenticated Studio API."""

import asyncio
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from agent.sandbox.studio.protocol import MAX_REQUEST, MEDIA, Launch, ProviderError
from agent.sandbox.studio.worker import Worker


def app_for(worker: Worker) -> Starlette:
    async def sweep() -> None:
        while True:
            await asyncio.sleep(30)
            try:
                await asyncio.to_thread(worker.journal.expire)
            except Exception:
                worker.ready = False
                raise

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        sweeper = asyncio.create_task(sweep())
        try:
            yield
        finally:
            sweeper.cancel()
            try:
                with suppress(asyncio.CancelledError):
                    await sweeper
            finally:
                await worker.stop()

    async def serve(request: Request) -> Response:
        try:
            if not worker.ready:
                raise ProviderError(503)
            if request.url.path == "/profile":
                return JSONResponse(worker.provider.model_dump(mode="json"))
            if request.url.path == "/launch":
                raw = bytearray()
                async with asyncio.timeout(4):
                    async for piece in request.stream():
                        if len(raw) + len(piece) > MAX_REQUEST:
                            raise ProviderError(413)
                        raw.extend(piece)
                job = await worker.durable(worker.submit(Launch.model_validate_json(raw)))
            else:
                scope = request.path_params["scope"]
                rid = request.path_params.get("rid")
                if not re.fullmatch("[0-9a-f]{64}", scope) or (rid and not re.fullmatch("[0-9a-f]{32}", rid)):
                    raise ProviderError(404)
                if not rid:
                    rows = await asyncio.to_thread(worker.journal.recent, scope)
                    return JSONResponse([r.model_dump(mode="json") for r in rows if worker.allows(r)])
                if request.method == "POST":
                    job = await worker.durable(worker.cancel(scope, rid))
                else:
                    job = await asyncio.to_thread(worker.journal.get, scope, rid)
                if request.url.path.endswith("/media") and worker.allows(job):
                    content = await asyncio.to_thread(worker.journal.content, job)
                    return Response(content, media_type=MEDIA[job.approval.case.profile])
            if not worker.allows(job):
                raise ProviderError(404)
            return Response(job.model_dump_json(), media_type="application/json")
        except ProviderError as exc:
            return Response(status_code=exc.status)
        except ValidationError:
            return Response(status_code=422)
        except Exception:
            return Response(status_code=503)

    return Starlette(
        routes=[
            Route("/profile", serve),
            Route("/launch", serve, methods=["POST"]),
            Route("/runs/{scope}", serve),
            Route("/runs/{scope}/{rid}", serve),
            Route("/runs/{scope}/{rid}/cancel", serve, methods=["POST"]),
            Route("/runs/{scope}/{rid}/media", serve),
        ],
        lifespan=lifespan,
    )
