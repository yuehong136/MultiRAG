"""Static model reads. Each server mounts these behind its own authentication dependency."""

import base64
import sys

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from api.db.services import model_provider_service, static_model_catalog

all_models_router = APIRouter()


def error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"code": status, "message": message}, status_code=status)


def has_body(request: Request) -> bool:
    return request.headers.get("content-length", "0") != "0" or "transfer-encoding" in request.headers


@all_models_router.get("/all-models")
def list_all_models(request: Request) -> JSONResponse:
    # The shared CLI uses a zero-based offset and size zero for the full catalog.
    query = request.query_params
    values = [query.get("page", "0"), query.get("page_size", "0")]
    if has_body(request) or set(query) - {"page", "page_size"} or len(query.multi_items()) != len(query) or any(len(value) > 19 or not value.isascii() or not value.isdecimal() for value in values):
        return error(400, "Invalid catalog pagination")
    page, size = map(int, values)
    if size > sys.maxsize or (page and not size) or page * size > sys.maxsize:
        return error(400, "Invalid catalog pagination")
    try:
        rows, total = static_model_catalog.list_all_models(page, size)
    except (OSError, ValueError):
        return error(503, "Model catalog unavailable")
    return JSONResponse({"code": 0, "message": "success", "data": rows, "total": total})


@all_models_router.get("/all-models/{model_name:path}")
def show_model(model_name: str, request: Request) -> JSONResponse:
    # FastAPI decodes %2F before matching the path. Keep the full Base64 selector.
    try:
        raw = base64.b64decode(model_name, validate=True)
        name = raw.decode("utf-8")
    except ValueError:
        return error(400, "Invalid encoded model name")
    if not name.strip() or base64.b64encode(raw).decode("ascii") != model_name or request.url.query or has_body(request):
        return error(400, "Invalid encoded model name")
    try:
        row = static_model_catalog.get_model_by_name_or_alias(name)
    except (OSError, ValueError):
        return error(503, "Model catalog unavailable")
    if row is None:
        return error(404, "Model not found")
    return JSONResponse({"code": 0, "message": "success", "data": row})


# Admin catalog access is static. The user server resolves tenant selectors
# separately before calling the same public projection.
router = APIRouter()
router.include_router(all_models_router)


@router.get("/providers/{provider_name}/models/{model_name:path}")
def show_provider_model(provider_name: str, model_name: str, request: Request) -> JSONResponse:
    regions = request.query_params.getlist("region")
    if has_body(request) or not model_name.strip() or set(request.query_params) - {"region"} or len(regions) > 1:
        return error(400, "Invalid provider model request")
    region = regions[0] if regions else ""
    try:
        rows = model_provider_service.public_catalog(provider_name, region)
    except ValueError:
        return error(422, "Invalid provider region")
    except LookupError:
        return error(404, "Provider not found")
    for model in rows:
        if model.model_name == model_name:
            row = {"provider_name": provider_name, "region": region, "name": model.model_name, **model.model_dump(by_alias=True, exclude={"model_name"})}
            return JSONResponse({"code": 0, "message": "success", "data": row})
    return error(404, "Model not found")
