"""Public, bundled ingestion pipeline catalog."""

import logging

from fastapi import APIRouter, Query, Response
from fastapi.responses import JSONResponse

from api.utils.api_utils import get_result
from api.utils.builtin_pipelines import list_builtin_pipelines
from common.constants import RetCode

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/pipelines", summary="列出内置文档解析流程")
def list_pipelines(pipeline_type: str = Query(default="builtin", alias="type")) -> Response:
    if pipeline_type not in ("", "builtin"):
        return JSONResponse({"code": RetCode.BAD_REQUEST, "message": "Unsupported pipeline type"}, status_code=400)
    try:
        return get_result(data=list_builtin_pipelines())
    except Exception:
        logger.exception("Failed to load builtin pipeline templates")
        return JSONResponse({"code": RetCode.SERVER_ERROR, "message": "Builtin pipeline catalog unavailable"}, status_code=500)
