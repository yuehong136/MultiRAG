"""request_id 中间件（方案 §8-3）：生成/透传 X-Request-ID 并绑定日志上下文。

纯 ASGI 形态（不用 BaseHTTPMiddleware：其响应包装会破坏 SSE 流式背压）。
tenant_id 由鉴权 user_loader 绑定（api/apps/__init__.py::load_user），
两者经 common/log_ctx 的 contextvar 注入每条日志。
"""

import logging
import time
import uuid

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from common.log_ctx import bind_log_context, clear_log_context

REQUEST_ID_HEADER = "X-Request-ID"


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        incoming = headers.get(REQUEST_ID_HEADER.lower().encode())
        request_id = incoming.decode("latin-1") if incoming else uuid.uuid4().hex
        bind_log_context(request_id=request_id)

        async def send_with_request_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if "document_update_request_id" in scope:
                    # The PATCH-local adapter owns a generated ID for its body
                    # and response. Preserve that binding through this outer hook.
                    headers[REQUEST_ID_HEADER] = scope["document_update_request_id"]
                else:
                    headers.append(REQUEST_ID_HEADER, request_id)
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            clear_log_context()


class AccessLogMiddleware:
    """按响应状态记录一次访问，不缓冲流，不记录查询内容、路径参数或请求头。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = time.monotonic()
        status = 500
        size = 0

        async def track_response(message: Message) -> None:
            nonlocal status, size
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body":
                size += len(message.get("body", b""))
            await send(message)

        try:
            await self.app(scope, receive, track_response)
        finally:
            level = logging.ERROR if status >= 500 else logging.WARNING if status >= 400 else logging.INFO
            query_len = len(scope.get("query_string", b""))
            logging.getLogger("multirag.access").log(
                level,
                "HTTP request status=%d method=%s path=%s latency=%.6f size=%d has_query=%s query_len=%d",
                status,
                scope["method"],
                getattr(scope.get("route"), "path", "<unmatched>"),
                time.monotonic() - started,
                size,
                bool(query_len),
                query_len,
            )
