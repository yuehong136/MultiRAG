"""A separate process that executes Runs. Nothing in the API starts it.

One loop claims, renews and watches. It never executes a graph, so a graph that
blocks cannot stop a renewal. Every Run gets a thread with a loop and database
connections of its own. A thread cannot be ended from outside, so its place
stays taken until it has really finished. Valkey only shortens the wait for new
work, and PostgreSQL is asked every few seconds anyway.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import socket
import sys
import threading
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Literal
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from agent.progress import ENGINE, OutcomeUnknown, ProgressError, ProgressUnreadable, ProgressUnsavable
from api.run_platform.access import Access, Background
from api.run_platform.commands import Refused
from api.run_platform.endings import finish, withdraw, withdrawn
from api.run_platform.execution import Sessions
from api.run_platform.lease import LEASE, Candidate, Held, candidates, give_back, interrupt, renew, take
from api.run_platform.maintenance import stranded
from api.run_platform.preflight import GraphRefused
from api.run_platform.progress import advance
from api.run_platform.tools import NO_TOOLS, Tools

LOGGER = logging.getLogger(__name__)
EXIT_STUCK = 3

# Why an executor has to stop. Only "shutdown" may give the Run back.
Reason = Literal["lost", "revoked", "source_changed", "stuck", "shutdown"]
# Calls the function for every hint, and waits for a free place before it asks for one.
Hints = Callable[[Callable[[], None], asyncio.Event], Coroutine[Any, Any, None]]


@dataclass(frozen=True, slots=True)
class Limits:
    """Trial values. Measure again before many Runs share one database."""

    slots: int = 4
    lease: timedelta = LEASE
    renew: float = 10.0
    # Stop by the local clock well before the database would refuse a write.
    unconfirmed: float = 20.0
    scan: float = 5.0
    step: float = 600.0
    leave: float = 60.0
    exit: float = 60.0
    # A candidate that failed for an unknown reason must not hold up the others.
    avoid: float = 30.0


@dataclass(frozen=True, slots=True)
class Host:
    """What a trusted process brings along. ``engine`` is called once per loop."""

    engine: Callable[[], AsyncEngine]
    generation: str
    background: Background = field(repr=False)
    # Only finish what this engine has begun, while a newer release takes new Runs.
    drain: bool = False
    tools: Tools = field(default=NO_TOOLS, repr=False)


def _sessions(engine: AsyncEngine) -> Sessions:
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


def loop_factory() -> asyncio.AbstractEventLoop:
    # Async psycopg cannot run on the Proactor loop.
    return asyncio.SelectorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()


class Job:
    """One Run in this process. The control loop writes, the thread of the Run reads."""

    def __init__(self, held: Held, access: Access, found: Candidate, confirmed: float) -> None:
        self.held = held
        self.access = access
        self.user_id = found.principal["user_id"]
        self.suspect = found.suspect
        self.confirmed = self.attempted = confirmed
        self.renewal: asyncio.Task[None] | None = None
        self.stopped_at: float | None = None
        self.reason: Reason | None = None
        self._step = -1
        self._moved = confirmed
        self._lock = threading.Lock()
        self._task: tuple[asyncio.AbstractEventLoop, asyncio.Task[Any]] | None = None

    def stopped(self) -> bool:
        return self.reason is not None

    def stop(self, reason: Reason) -> None:
        with self._lock:
            if self.reason is None:
                self.reason, self.stopped_at = reason, time.monotonic()
                # A valid lease has to be given back, so let the nodes notice it themselves.
                if self._task is not None and reason != "shutdown":
                    loop, task = self._task
                    with contextlib.suppress(RuntimeError):  # its loop has just closed
                        loop.call_soon_threadsafe(task.cancel)

    def attach(self, task: asyncio.Task[Any] | None) -> None:
        with self._lock:
            self._task = (task.get_loop(), task) if task is not None else None

    async def moved(self, step: int, event: dict[str, Any]) -> None:
        if step != self._step:
            if self._step >= 0:
                self.suspect = False
            self._step, self._moved = step, time.monotonic()

    def progressed(self) -> None:
        """A saved model turn moves no step, but nobody has to repeat it."""
        self.suspect, self._moved = False, time.monotonic()

    def stuck(self, now: float, limit: float) -> bool:
        return now - self._moved > limit


async def execute(host: Host, sessions: Sessions, job: Job, leaving: Callable[[], bool]) -> str:
    """Advance one Run as far as it goes and commit how it ended. Returns a word for the log."""
    try:
        return await _advance(host, sessions, job, leaving)
    except Refused as refusal:
        if withdrawn(refusal) is None:
            raise
    async with sessions() as db, db.begin():
        await withdraw(db, job.access, host.generation, job.held.run_id)
    return "withdrawn"


async def _advance(host: Host, sessions: Sessions, job: Job, leaving: Callable[[], bool]) -> str:
    held, access = job.held, job.access
    error: str | None = None
    try:
        outcome = await advance(sessions, access, host.generation, held, user_id=job.user_id, emit=job.moved, stopped=job.stopped, leaving=leaving, tools=host.tools, progressed=job.progressed)
    except ProgressUnreadable:
        async with sessions() as db, db.begin():
            await interrupt(db, host.generation, held, "progress_unreadable")
        return "interrupted"
    except OutcomeUnknown:
        async with sessions() as db, db.begin():
            await interrupt(db, host.generation, held, "outcome_unknown")
        return "outcome_unknown"
    except ProgressUnsavable as unsavable:
        outcome, error = "failed", unsavable.code
    except GraphRefused as refused:
        # It was admitted, so what this host declares about its tools has changed since.
        outcome, error = "failed", str(refused)
    except (ProgressError, Refused, SQLAlchemyError, OSError, MemoryError):
        # Nothing is known about the graph. The saved step stays as it is.
        raise
    except Exception:
        outcome, error = "failed", "workflow_failed"
    if outcome == "stopped":
        if job.reason in {None, "shutdown"}:
            async with sessions() as db, db.begin():
                await give_back(db, host.generation, held)
        return outcome
    if outcome == "waiting_input":
        return outcome
    async with sessions() as db, db.begin():
        await finish(db, access, host.generation, held, error=error or ("workflow_failed" if outcome == "failed" else None))
    return outcome


class Worker:
    def __init__(self, host: Host, limits: Limits | None = None, *, hints: Hints | None = None) -> None:
        self._host = host
        self._limits = limits or Limits()
        self._hints = hints
        self._name = f"{socket.gethostname()[:40]}:{os.getpid()}:{uuid4().hex[:8]}"
        self._jobs: dict[str, Job] = {}
        self._avoid: dict[str, float] = {}
        # A renewal outlives its job, because it may have to end a withdrawn Run.
        self._renewals: set[asyncio.Task[None]] = set()
        self._leaving: float | None = None
        self._stuck = False

    def leave(self) -> None:
        """Take nothing new and give every Run back at its next saved step."""
        if self._leaving is None:
            self._leaving = time.monotonic()
        self._work.set()

    async def run(self) -> bool:
        """Work until ``leave``. False means that a thread did not end, and the process must."""
        self._loop = asyncio.get_running_loop()
        self._work, self._free = asyncio.Event(), asyncio.Event()
        engine = self._host.engine()
        sessions = _sessions(engine)
        background = {asyncio.create_task(self._claim(sessions))}
        LOGGER.info("run_event=worker_started name=%s engine=%d slots=%d drain=%s", self._name, ENGINE, self._limits.slots, self._host.drain)
        if self._hints is not None:
            background.add(asyncio.create_task(self._hints(self._work.set, self._free)))
        try:
            while not self._done():
                self._watch(sessions, time.monotonic())
                for task in [task for task in background if task.done()]:
                    background.discard(task)
                    if (failure := task.exception()) is not None:
                        LOGGER.error("run_event=worker_failed error=%s", type(failure).__name__)
                        self._stuck = True
                        self.leave()
                await asyncio.sleep(0.2)
        finally:
            for task in background:
                task.cancel()
            await asyncio.gather(*background, *self._renewals, return_exceptions=True)
            await engine.dispose()
        return not self._stuck and not self._jobs

    def _done(self) -> bool:
        return self._leaving is not None and all(self._overdue(job) for job in self._jobs.values())

    def _overdue(self, job: Job) -> bool:
        """Told to stop long ago, and its thread still runs."""
        return job.stopped_at is not None and time.monotonic() - job.stopped_at > self._limits.exit

    def _watch(self, sessions: Sessions, now: float) -> None:
        limits = self._limits
        for run_id, job in list(self._jobs.items()):
            if job.reason is None:
                if job.stuck(now, limits.step):
                    self._stop(run_id, job, "stuck")
                elif now - job.confirmed > limits.unconfirmed:
                    self._stop(run_id, job, "lost")
                elif self._leaving is not None and now - self._leaving > limits.leave:
                    self._stop(run_id, job, "shutdown")
                elif now - job.confirmed > limits.renew and now - job.attempted > 1 and (job.renewal is None or job.renewal.done()):
                    job.attempted = now
                    job.renewal = asyncio.create_task(self._renew(sessions, run_id, job))
                    self._renewals.add(job.renewal)
                    job.renewal.add_done_callback(self._renewals.discard)
            elif self._overdue(job) and not self._stuck:
                LOGGER.critical("run_event=executor_stuck run_id=%s reason=%s", run_id, job.reason)
                self._stuck = True
                self.leave()

    def _stop(self, run_id: str, job: Job, reason: Reason) -> None:
        # A cancelled or finished Run is lost too, and that is not a problem.
        LOGGER.log(logging.INFO if reason == "lost" else logging.WARNING, "run_event=executor_stopped run_id=%s reason=%s", run_id, reason)
        job.stop(reason)

    async def _renew(self, sessions: Sessions, run_id: str, job: Job) -> None:
        started = time.monotonic()
        try:
            async with asyncio.timeout(self._limits.renew / 2), sessions() as db, db.begin():
                await renew(db, job.access, self._host.generation, job.held, lease=self._limits.lease)
        except Refused as refusal:
            if refusal.code == "RUN_STATE_CONFLICT":
                if run_id in self._jobs:  # or it has just ended by itself
                    self._stop(run_id, job, "lost")
            elif (reason := withdrawn(refusal)) is not None:
                self._stop(run_id, job, "revoked" if reason == "revoked" else "source_changed")
                await self._withdraw(sessions, job.access, run_id)
        except (SQLAlchemyError, OSError) as error:  # TimeoutError is an OSError
            LOGGER.warning("run_event=renewal_failed run_id=%s error=%s", run_id, type(error).__name__)
        else:
            job.confirmed = started

    async def _withdraw(self, sessions: Sessions, access: Access, run_id: str) -> None:
        try:
            async with asyncio.timeout(self._limits.renew / 2), sessions() as db, db.begin():
                if await withdraw(db, access, self._host.generation, run_id):
                    LOGGER.warning("run_event=run_withdrawn run_id=%s", run_id)
        except (Refused, SQLAlchemyError, OSError) as error:
            self._avoid[run_id] = time.monotonic() + self._limits.avoid
            LOGGER.warning("run_event=withdraw_failed run_id=%s error=%s", run_id, type(error).__name__)

    async def _claim(self, sessions: Sessions) -> None:
        reported = 0.0
        while True:
            self._work.clear()
            more = False
            self._set_free()
            if self._leaving is None and len(self._jobs) < self._limits.slots:
                try:
                    more = await self._scan(sessions)
                    if time.monotonic() - reported > 60:
                        reported = time.monotonic()
                        await self._report(sessions)
                except (Refused, SQLAlchemyError, OSError) as error:
                    LOGGER.warning("run_event=scan_failed error=%s", type(error).__name__)
            if not more:
                with contextlib.suppress(TimeoutError):
                    # Spread the workers, or all of them ask at the same moment.
                    await asyncio.wait_for(self._work.wait(), self._limits.scan * random.uniform(0.8, 1.2))

    async def _scan(self, sessions: Sessions) -> bool:
        """Fill the free places. True if it is worth asking again at once.

        A graph that ends its process takes the other Runs there along. If two
        such graphs or their victims met again and again, healthy Runs would be
        interrupted for it. So a process executes only one suspect at a time.
        """
        now = time.monotonic()
        self._avoid = {run_id: until for run_id, until in self._avoid.items() if until > now}
        size = 4 * self._limits.slots
        async with sessions() as db, db.begin():
            found = await candidates(db, self._host.generation, limit=size, fresh=not self._host.drain, suspects=not self._has_suspect(), avoid={*self._avoid, *self._jobs})
        taken = 0
        for candidate in found:
            if self._leaving is not None or len(self._jobs) >= self._limits.slots:
                return False
            if candidate.suspect and self._has_suspect():
                continue
            taken += await self._take(sessions, candidate)
        return taken > 0 and len(found) == size

    def _has_suspect(self) -> bool:
        return any(job.suspect for job in self._jobs.values())

    async def _take(self, sessions: Sessions, found: Candidate) -> bool:
        started = time.monotonic()
        try:
            access = self._host.background(found.principal)
        except Refused:
            self._avoid[found.run_id] = started + self._limits.avoid
            return False
        try:
            async with sessions() as db, db.begin():
                held = await take(db, access, self._host.generation, found, owner=self._name, lease=self._limits.lease)
        except Refused as refusal:
            if withdrawn(refusal) is not None:
                await self._withdraw(sessions, access, found.run_id)
            elif refusal.code != "RUN_STATE_CONFLICT":
                self._avoid[found.run_id] = started + self._limits.avoid
            return False
        except (SQLAlchemyError, OSError) as error:
            # The lease may exist. If so, nobody renews it, and the next scan after it ends continues.
            self._avoid[found.run_id] = started + self._limits.avoid
            LOGGER.warning("run_event=claim_failed run_id=%s error=%s", found.run_id, type(error).__name__)
            return False
        if held is None:
            return False
        LOGGER.info("run_event=claimed run_id=%s fence=%d", held.run_id, held.fence)
        job = self._jobs[held.run_id] = Job(held, access, found, started)
        self._set_free()
        threading.Thread(target=self._thread, args=(job,), name="run-" + held.run_id[:8], daemon=True).start()
        return True

    def _set_free(self) -> None:
        if self._leaving is None and len(self._jobs) < self._limits.slots:
            self._free.set()
        else:
            self._free.clear()

    async def _report(self, sessions: Sessions) -> None:
        async with sessions() as db, db.begin():
            left = await stranded(db, self._host.generation)
        if left:
            LOGGER.error("run_event=other_engine_left count=%d engines=%s oldest_run_id=%s", len(left), sorted({engine or 0 for _, engine in left}), left[0][0])

    def _thread(self, job: Job) -> None:
        run_id = job.held.run_id
        try:
            with asyncio.Runner(loop_factory=loop_factory) as runner:
                result = runner.run(self._execute(job))
            LOGGER.info("run_event=executed run_id=%s result=%s", run_id, result)
        except BaseException as error:
            # Never the message. It can hold parts of the graph or of a statement.
            LOGGER.warning("run_event=executor_ended run_id=%s error=%s cause=%s", run_id, type(error).__name__, type(error.__cause__).__name__)
        with contextlib.suppress(RuntimeError):  # the control loop has given up on this thread
            self._loop.call_soon_threadsafe(self._ended, run_id)

    def _ended(self, run_id: str) -> None:
        del self._jobs[run_id]
        self._work.set()

    async def _execute(self, job: Job) -> str:
        engine = self._host.engine()
        try:
            job.attach(asyncio.current_task())
            if job.stopped():
                return "stopped"
            return await execute(self._host, _sessions(engine), job, lambda: self._leaving is not None)
        except asyncio.CancelledError:
            return "stopped"
        finally:
            job.attach(None)
            await engine.dispose()
