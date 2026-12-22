"""Author a private skill from a compilation node. Publishing never executes the skill."""

from fastapi import APIRouter, Response
from pydantic import Field

from api.apps.restful_apis.skill_use_api import DB, Interactive, UseRoute, success
from api.skills import knowledge_methods as methods
from api.skills.knowledge_rules import NodeId, Publish, Rehearsal, Withdraw
from api.skills.knowledge_sources import fragments
from api.skills.schemas import StrictModel
from api.skills.usage import Identity

router = APIRouter(prefix="/datasets/{dataset_id}/compiled-methods", route_class=UseRoute)


@router.get("/{node_id}")
async def desk(dataset_id: Identity, node_id: NodeId, actor: Interactive, db: DB) -> Response:
    return success(await methods.desk(db, actor, dataset_id, node_id))


class FragmentSearch(StrictModel):
    page: int = Field(default=1, ge=1, le=1000)
    query: str = Field(default="", max_length=160)


@router.post("/{node_id}/sources/{document_id}")
async def sources(dataset_id: Identity, node_id: NodeId, document_id: Identity, body: FragmentSearch, actor: Interactive, db: DB) -> Response:
    return success(await fragments(db, actor, dataset_id, node_id, document_id, body.page, body.query))


@router.post("/{node_id}/rehearse")
async def rehearse(dataset_id: Identity, node_id: NodeId, body: Rehearsal, actor: Interactive, db: DB) -> Response:
    return success(await methods.rehearse(db, actor, dataset_id, node_id, body))


@router.post("/{node_id}/publish")
async def publish(dataset_id: Identity, node_id: NodeId, body: Publish, actor: Interactive, db: DB) -> Response:
    return success(await methods.publish(db, actor, dataset_id, node_id, body))


@router.post("/{node_id}/withdraw")
async def withdraw(dataset_id: Identity, node_id: NodeId, body: Withdraw, actor: Interactive, db: DB) -> Response:
    return success(await methods.withdraw(db, actor, dataset_id, node_id, body))
