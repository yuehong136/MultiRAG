"""Only fixed progress labels reach the client. No global logger or model traces."""

from collections.abc import Awaitable, Callable

Progress = Callable[[str], Awaitable[None]]
START = "<START_DEEP_RESEARCH>"
END = "<END_DEEP_RESEARCH>"


async def emit(callback: Progress | None, message: str) -> None:
    if callback is not None:
        await callback(message)
