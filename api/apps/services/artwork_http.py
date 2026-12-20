"""Read limits and non-echoing validation for private drawing requests only."""

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException

from api.db.services.image_request import ImageGenerationError
from api.media.artwork_protocol import MAX_MANIFEST

_FIELDS = frozenset(
    """request_id model_id prompt source params image_ids mask_file_id artwork_context inputs operation parent_version_id artwork_id
schema_version role file_id version_id output kind layers canvas layer_id source_file_id source_width source_height width height z_index bounds transform
mode text visible opacity font_key value size_px line_height_px color align dx dy rotate_deg scale_x scale_y title primary_version_id purpose format
favorite from until limit cursor batch_id output_index render_id if-match idempotency-key""".split()
)


async def _bounded(request: Request, limit: int) -> Request:
    length = request.headers.get("content-length")
    if length and (not length.isdecimal() or len(length) > 10 or int(length) > limit):
        raise ImageGenerationError("payload_too_large", 413)
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise ImageGenerationError("payload_too_large", 413)
        data.extend(chunk)

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": bytes(data), "more_body": False}

    return Request(request.scope, receive=receive)


class ArtworkRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()
        limit = MAX_MANIFEST if "/image-artworks" in self.path else 1024 * 1024

        async def handle(request: Request) -> Response:
            try:
                if request.method in {"POST", "PUT", "PATCH"}:
                    request = await _bounded(request, limit)
                result = await handler(request)
            except RequestValidationError as exc:
                fields = [key for key in exc.errors()[0]["loc"] if isinstance(key, int) or str(key).lower() in _FIELDS]
                result = JSONResponse({"detail": "invalid_image_request", "field": fields}, status_code=422)
            except ImageGenerationError as err:
                result = JSONResponse({"detail": err.code}, status_code=err.status)
            except HTTPException as err:
                if err.status_code not in (401, 403):
                    raise
                result = JSONResponse({"detail": "interactive_login_required"}, status_code=err.status_code, headers=err.headers)
            result.headers["Cache-Control"] = "private, no-store"
            return result

        return handle
