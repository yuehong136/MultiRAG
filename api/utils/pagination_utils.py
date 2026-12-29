"""Public REST pagination bounds and unambiguous integer query values."""

import re
import sys
from typing import Annotated, Any

from fastapi import Query, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BeforeValidator

REST_API_MAX_PAGE_SIZE = 100
PageQuery = Annotated[int, Query(ge=1, description="Page number")]
PageSizeQuery = Annotated[int, Query(ge=1, le=REST_API_MAX_PAGE_SIZE, description="Items per page")]


class _PaginationError(ValueError):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


def validate_pagination(page: object, page_size: object) -> None:
    """Bound the end of the requested page before constructing a storage query."""
    if type(page) is not int or page < 1:
        raise _PaginationError("page", "page must be a positive integer")
    if type(page_size) is not int or not 1 <= page_size <= REST_API_MAX_PAGE_SIZE:
        raise _PaginationError("page_size", f"page_size must be between 1 and {REST_API_MAX_PAGE_SIZE}")
    if page > sys.maxsize // page_size:
        raise _PaginationError("page", "pagination offset is too large")


def _query_number(request: Request, name: str, default: int) -> int:
    values = request.query_params.getlist(name)
    if not values:
        return default
    if len(values) != 1:
        raise _PaginationError(name, f"{name} must be provided once")
    raw = values[0].strip()
    if not re.fullmatch(r"[+-]?[0-9]+", raw):
        raise _PaginationError(name, f"{name} must be an integer")
    # Keep arbitrary-length decimal input out of int() and diagnostics.
    digits = raw.lstrip("+-").lstrip("0") or "0"
    if len(digits) > len(str(sys.maxsize)):
        raise _PaginationError(name, f"{name} must be an integer")
    return -int(digits) if raw.startswith("-") else int(digits)


async def parse_pagination(request: Request) -> tuple[int, int]:
    """Use as a route dependency with PageQuery and PageSizeQuery for OpenAPI."""
    try:
        page = _query_number(request, "page", 1)
        page_size = _query_number(request, "page_size", 30)
        validate_pagination(page, page_size)
    except _PaginationError as exc:
        raise RequestValidationError([{"type": "value_error", "loc": ("query", exc.field), "msg": str(exc)}]) from exc
    return page, page_size


def validate_rest_api_page_size(value: Any) -> int:
    """Preserve explicit zero where allowed; reject coercion and oversize values."""
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        value = int(value)
    if type(value) is not int or not 0 <= value <= REST_API_MAX_PAGE_SIZE:
        raise ValueError(f"page_size must be an integer between 0 and {REST_API_MAX_PAGE_SIZE}")
    return value


RestPageSize = Annotated[int, BeforeValidator(validate_rest_api_page_size)]


def require_unique_pagination(request: Request) -> None:
    """Do not let Starlette silently choose the last repeated pagination value."""
    for name in ("page", "page_size"):
        values = request.query_params.getlist(name)
        if len(values) > 1:
            raise RequestValidationError([{"type": "value_error", "loc": ("query", name), "msg": f"{name} must be supplied only once", "input": values}])


def validate_rest_api_pagination(request: Request) -> None:
    require_unique_pagination(request)
    for name in ("page", "page_size"):
        values = request.query_params.getlist(name)
        if name == "page" and values and not re.fullmatch(r"[0-9]+", values[0]):
            raise RequestValidationError([{"type": "value_error", "loc": ("query", name), "msg": "page must be a non-negative integer", "input": values[0]}])
        if name == "page_size" and values:
            try:
                validate_rest_api_page_size(values[0])
            except ValueError as error:
                raise RequestValidationError([{"type": "value_error", "loc": ("query", name), "msg": str(error), "input": values[0]}]) from error


def _list_number(value: Any, default: int, *, minimum: int | None = 0) -> int:
    """Only chat and document lists use defaults for invalid query values."""
    if type(value) is int:
        parsed = value
    elif isinstance(value, str) and re.fullmatch(r"-?[0-9]+", value):
        parsed = int(value)
    else:
        return default
    return parsed if minimum is None or parsed >= minimum else default


def chat_page(value: Any) -> int:
    return _list_number(value, 0)


def first_page(value: Any) -> int:
    return _list_number(value, 1, minimum=1)


def chat_size(value: Any) -> int:
    return _list_number(value, 0, minimum=None)


def session_size(value: Any) -> int:
    return _list_number(value, 30, minimum=None)


def document_size(value: Any) -> int:
    return _list_number(value, 30)
