"""Run one process of the pilot by hand. Nothing in the repository starts these.

All of them take the generation and the declared tools from ``run_platform`` in
the configuration, like the API does.

python -m api.run_platform gate open|drain
python -m api.run_platform worker
python -m api.run_platform dispatcher
python -m api.run_platform settler
python -m api.run_platform retire --engine <older engine>
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
from collections.abc import Callable, Sequence

# The API and the task executor do the same. A blocked download delays every start.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

LOGGER = logging.getLogger(__name__)


def _arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m api.run_platform", description="Processes of the Run pilot")
    commands = parser.add_subparsers(dest="command", required=True)
    worker = commands.add_parser("worker", help="execute Runs")
    worker.add_argument("--slots", type=int, default=4)
    worker.add_argument("--drain", action="store_true", help="only finish what this engine has begun")
    commands.add_parser("dispatcher", help="send committed notifications")
    commands.add_parser("settler", help="end cancelled Runs from the evidence about their actions")
    retire = commands.add_parser("retire", help="end the Runs of an engine whose last worker is gone")
    retire.add_argument("--engine", type=int, required=True)
    gate = commands.add_parser("gate", help="open the ledger for the configured generation, or let it run empty")
    gate.add_argument("mode", choices=["open", "drain"])
    gate.add_argument("--replace", metavar="GENERATION", help="the older generation that ends here for good")
    arguments = parser.parse_args(argv)
    if arguments.command == "worker" and arguments.slots < 1:
        parser.error("--slots must be positive")
    return arguments


def _on_signal(leave: Callable[[], None]) -> None:
    loop = asyncio.get_running_loop()
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if (number := getattr(signal, name, None)) is not None:
            signal.signal(number, lambda *_: loop.call_soon_threadsafe(leave))


async def _serve(arguments: argparse.Namespace) -> int:
    from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

    from api.db.db_models import DATABASE_URL, engine_kwargs
    from api.db.services.canvas_run_access import background_access
    from api.run_platform.assembly import declared_tools, generation_of
    from api.run_platform.maintenance import retire, set_gate, stranded
    from common.app_config import get_app_config

    def engine() -> AsyncEngine:
        connect = {"connect_timeout": 5, "application_name": "run-" + arguments.command} | engine_kwargs.get("connect_args", {})
        return create_async_engine(DATABASE_URL, **(engine_kwargs | {"connect_args": connect, "hide_parameters": True}))

    pilot, redis = get_app_config().run_platform, get_app_config().redis
    generation, tools = generation_of(pilot), declared_tools(pilot)
    if arguments.command == "worker":
        # Only this process loads the graph and the model clients.
        from api.run_platform.stream import hints
        from api.run_platform.worker import EXIT_STUCK, Host, Limits, Worker

        worker = Worker(Host(engine, generation, background_access, drain=arguments.drain, tools=tools), Limits(slots=arguments.slots), hints=hints(redis, generation))
        _on_signal(worker.leave)
        return 0 if await worker.run() else EXIT_STUCK
    pool = engine()
    sessions = async_sessionmaker(pool, expire_on_commit=False, autoflush=False)
    try:
        if arguments.command in ("dispatcher", "settler"):
            leaving = asyncio.Event()
            _on_signal(leaving.set)
            if arguments.command == "settler":
                from api.run_platform.settler import Clerk, Settler

                await Settler(Clerk(sessions, generation, background_access, tools)).run(leaving)
                return 0
            from api.run_platform.dispatcher import serve
            from api.run_platform.stream import client

            async with client(redis) as connection:
                await serve(sessions, connection, generation, leaving)
            return 0
        if arguments.command == "gate":
            async with sessions() as db, db.begin():
                await set_gate(db, generation, arguments.mode, replace=arguments.replace)
            LOGGER.info("run_event=gate_set generation=%s mode=%s", generation, arguments.mode)
            return 0
        ended = 0
        while True:
            async with sessions() as db, db.begin():
                left = [run_id for run_id, _ in await stranded(db, generation, engine=arguments.engine)]
            before = ended
            for run_id in left:
                async with sessions() as db, db.begin():
                    if await retire(db, generation, run_id, engine=arguments.engine):
                        ended += 1
                        LOGGER.warning("run_event=engine_retired run_id=%s engine=%d", run_id, arguments.engine)
            if ended == before:
                LOGGER.info("run_event=retire_finished engine=%d ended=%d", arguments.engine, ended)
                return 0
    finally:
        await pool.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _arguments(argv)
    # Replace what an import may have set up, or the default level hides every event below.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s", force=True)
    from api.run_platform.execution import loop_factory
    from common.bootstrap import ensure_initialized

    # Configuration only. A Run of this pilot reads neither documents nor files.
    ensure_initialized(initialize_resources=False)
    with asyncio.Runner(loop_factory=loop_factory) as runner:
        code = runner.run(_serve(arguments))
        if code:
            # A thread that cannot be ended would keep the interpreter alive.
            logging.shutdown()
            os._exit(code)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
