"""Request validation shared by the system and admin variable endpoints."""

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class VariableSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    var_name: str = Field(min_length=1, max_length=128)
    var_value: str


async def read_variable_update(request: Request) -> VariableSet:
    # Keep submitted settings out of validation errors, including the offending input.
    try:
        data = VariableSet.model_validate_json(await request.body())
    except ValidationError:
        raise HTTPException(status_code=422, detail="Invalid variable update") from None
    if not data.var_name.strip() or "\x00" in data.var_name or "\x00" in data.var_value:
        raise HTTPException(status_code=422, detail="Invalid variable update")
    return data


async def reject_legacy_selector(request: Request) -> None:
    if request.query_params or await request.body():
        raise HTTPException(status_code=400, detail="Use an encoded variable name in the path")
