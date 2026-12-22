"""A single executor slot. Browser disconnects never own or retry a dispatch."""

import asyncio
from collections.abc import Coroutine
from typing import Any, Protocol

from agent.sandbox.studio.journal import Failure, Journal, Receipt
from agent.sandbox.studio.protocol import TIME_LIMIT, Artifact, Launch, Profile, Provider, ProviderError
from api.run_platform import RunStatus


class Engine(Protocol):
    async def render(self, launch: Launch) -> bytes: ...
    async def verify(self, profile: Profile, candidate: bytes) -> bytes: ...
    async def reap(self) -> None: ...


class Worker:
    def __init__(self, provider: Provider, journal: Journal, engine: Engine) -> None:
        self.provider = provider
        self.journal = journal
        self.engine = engine
        self.ready = True
        self.lock = asyncio.Lock()
        self.task: asyncio.Task[None] | None = None
        self.stage: asyncio.Task[bytes] | None = None
        self.active: Receipt | None = None
        self.pending: set[asyncio.Task[Receipt]] = set()

    async def durable(self, op: Coroutine[Any, Any, Receipt]) -> Receipt:
        # Finish claim/cancel handoff even when the private connection closes during a commit.
        task = asyncio.create_task(op)
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)
        return await asyncio.shield(task)

    def allows(self, receipt: Receipt) -> bool:
        case = receipt.approval.case
        return case.environment == self.provider.environment.fingerprint() and self.provider.profile(case.pin.digest) == case.profile

    async def submit(self, launch: Launch) -> Receipt:
        auth = launch.approval
        if self.provider.profile(auth.case.pin.digest) != auth.case.profile:
            raise ProviderError(403)
        async with self.lock:
            if not self.ready:
                raise ProviderError(503)
            job, created = await asyncio.to_thread(self.journal.claim, auth, self.provider.environment)
            if created:
                self.active = job
                self.task = asyncio.create_task(self._execute(launch))
            return job

    async def cancel(self, scope: str, rid: str) -> Receipt:
        async with self.lock:
            current = self.active
            if current is None or current.approval.scope != scope or current.approval.run_id != rid:
                return await asyncio.to_thread(self.journal.get, scope, rid)
            if current.projection().lifecycle.status != RunStatus.CANCEL_REQUESTED:
                current = current.next("run.cancel_requested")
                await asyncio.to_thread(self.journal.save, current)
                self.active = current
                if self.stage and not self.stage.done():
                    self.stage.cancel()
            return current

    async def stop(self) -> None:
        self.ready = False
        if self.pending:
            await asyncio.gather(*self.pending, return_exceptions=True)
        active = self.active
        if active:
            await self.cancel(active.approval.scope, active.approval.run_id)
        if self.task:
            await self.task

    async def _step(self, launch: Launch, candidate: bytes | None, deadline: float) -> bytes:
        async with self.lock:
            current = self.active
            if not current or current.projection().lifecycle.status == RunStatus.CANCEL_REQUESTED:
                raise asyncio.CancelledError
            job = current.next("run.started" if candidate is None else "artifact.checking")
            await asyncio.to_thread(self.journal.save, job)
            self.active = job
            work = self.engine.render(launch) if candidate is None else self.engine.verify(launch.approval.case.profile, candidate)
            self.stage = asyncio.create_task(work)
        async with asyncio.timeout_at(deadline):
            return await self.stage

    async def _execute(self, launch: Launch) -> None:
        failure: Failure | None = None
        result = None
        artifact = None
        cleanup_failed = False
        verifying = False
        deadline = asyncio.get_running_loop().time() + TIME_LIMIT
        try:
            data = await self._step(launch, None, deadline)
            verifying = True
            result = await self._step(launch, data, deadline)
            artifact = Artifact.of(result)
        except asyncio.CancelledError:
            failure = "interrupted"
        except TimeoutError:
            failure = "timeout"
        except Exception:
            failure = "invalid_output" if verifying else "failed"
        if failure:
            # Do not admit another job or report cancellation until cleanup was confirmed.
            try:
                await self.engine.reap()
            except Exception:
                self.ready = False
                cleanup_failed = True
                failure = "interrupted"
        async with self.lock:
            current = self.active
            if current is None:
                self.ready = False
                return
            cancelled = current.projection().lifecycle.status == RunStatus.CANCEL_REQUESTED
            if cleanup_failed:
                terminal = current.next("run.interrupted", failure="interrupted")
            elif cancelled:
                terminal = current.next("run.cancelled")
            elif failure:
                terminal = current.next("run.interrupted" if failure == "interrupted" else "run.failed", failure=failure)
            else:
                terminal = current.next("run.completed", artifact=artifact)
            try:
                await asyncio.to_thread(self.journal.save, terminal, result if terminal.artifact else None)
            except Exception:
                self.ready = False
                raise
            finally:
                self.active = None
                self.stage = None
