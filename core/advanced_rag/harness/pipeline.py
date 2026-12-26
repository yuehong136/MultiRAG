"""Run a bounded set of claims in isolation, collecting in plan order."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from .types import ClaimTarget, Row


class Pipeline:
    def __init__(self, parallel: int) -> None:
        self._slots = asyncio.Semaphore(parallel)

    async def run(self, claims: tuple[ClaimTarget, ...], search: Callable[[ClaimTarget], Awaitable[Row]]) -> list[Row]:
        async def one(claim: ClaimTarget) -> Row:
            async with self._slots:
                return await search(claim)

        tasks = [asyncio.create_task(one(claim)) for claim in claims]
        try:
            return await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
