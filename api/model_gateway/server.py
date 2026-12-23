"""Process entry of the model gateway data plane.

Run with ``uv run python -m api.model_gateway.server``. The process refuses
to start unless ``model_gateway.enabled`` is true.
"""

import logging
import sys
from typing import Any

import uvicorn
from fastapi import FastAPI
from uvicorn.protocols.http.auto import AutoHTTPProtocol
from uvicorn.protocols.websockets.auto import AutoWebSocketsProtocol

from api.middleware.request_context import AccessLogMiddleware
from api.model_gateway import overload
from common.app_config import ModelGatewayConfig
from common.log_utils import init_root_logger


def server_options(settings: ModelGatewayConfig) -> dict[str, Any]:
    """How uvicorn runs the data plane: the event loop, and the limit on caller connections where there is one."""
    # psycopg's async driver needs add_reader/add_writer, which the Windows
    # proactor loop lacks; see the same choice in api/multirag_server.py.
    options: dict[str, Any] = {
        "access_log": False,
        "log_config": None,
        "host": settings.host,
        "port": settings.http_port,
        "log_level": "info",
        "loop": "asyncio:SelectorEventLoop" if sys.platform == "win32" else "auto",
    }
    room = overload.capacity(settings.max_connections)
    if room is not None:
        # The gate stands in front of uvicorn's HTTP protocol. A live transcription switches its connection to
        # uvicorn's WebSocket protocol, which then has to report its end to the same gate.
        gate = overload.ConnectionGate(room.connections)
        assert AutoWebSocketsProtocol is not None
        options.update(http=overload.gated(AutoHTTPProtocol, gate), ws=overload.counted(AutoWebSocketsProtocol, gate))
        logging.info("Model gateway takes at most %s caller connections at once", room.connections)
    return options


def serve(app: FastAPI, settings: ModelGatewayConfig) -> None:
    """Run ``app`` as the data plane process until it is told to stop."""
    logging.info("Model gateway listening on %s:%s", settings.host, settings.http_port)
    app.add_middleware(AccessLogMiddleware)
    uvicorn.run(app, **server_options(settings))


def main() -> None:
    init_root_logger("model_gateway")
    from common.app_config import get_app_config
    from common.bootstrap import ensure_initialized

    # Configuration and tracing only. A video operation lazily obtains object storage
    # without loading document stores. Tracing must be set up before the database
    # models are imported, which is why the application import comes later.
    ensure_initialized(initialize_resources=False)
    settings = get_app_config().model_gateway
    if not settings.enabled:
        raise SystemExit("model_gateway.enabled is false; set MULTIRAG_MODEL_GATEWAY__ENABLED=true to start the model gateway")

    from api.model_gateway.app import create_app

    serve(create_app(config=settings), settings)


if __name__ == "__main__":
    main()
