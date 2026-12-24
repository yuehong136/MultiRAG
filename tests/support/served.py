"""The model gateway behind the server it runs on, for tests that need a real socket."""

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

import uvicorn
from fastapi import FastAPI

from api.model_gateway import server
from common.app_config import ModelGatewayConfig


@contextmanager
def served(app: FastAPI, settings: ModelGatewayConfig) -> Iterator[int]:
    """Run ``app`` in a thread of its own with the data plane's server options; yields its port."""
    running = uvicorn.Server(uvicorn.Config(app, **{**server.server_options(settings), "log_level": "warning"}))
    thread = threading.Thread(target=running.run, name="gateway-under-test", daemon=True)
    thread.start()
    deadline = time.monotonic() + 60
    while not running.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("the server under test did not start")
        time.sleep(0.05)
    try:
        yield running.servers[0].sockets[0].getsockname()[1]
    finally:
        running.should_exit = True
        thread.join(30)
