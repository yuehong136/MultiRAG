"""A review is one revision and one deliverable. Guest URLs carry no project identifiers."""

from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Header, Query, Request, Response

from api.apps.creative_dependencies import Database, Match, Reader, RequestKey, StudioRoute, Writer, _ok
from api.db.services import studio_briefs, studio_jobs, studio_merge
from api.db.services import studio_feedback as feedback
from api.db.services import studio_reviews as reviews
from api.db.services.studio_store import Json
from api.media import studio_brief
from api.media.studio_collaboration import Decision, IssuePass, Note, OpenReview, Resolve, Secret
from api.media.studio_compare import Merge
from api.media.studio_protocol import Id

router = APIRouter(prefix="/creative", route_class=StudioRoute)
team = "/team/{project_id}/{branch_id}"
collection = team + "/reviews"
review = collection + "/{review_id}"
visitor = "/screenings/{link_id}"
ReviewKey = Annotated[Secret, Header(alias="X-Studio-Review")]
Known = Annotated[int | None, Query(ge=1)]


@router.post(team + "/merge")
async def propose_merge(db: Database, scope: Reader, body: Merge, match: Match = None) -> Json:
    return _ok(await studio_merge.compare(db, scope, body, match))


@router.get(collection)
async def list_reviews(db: Database, scope: Reader) -> Json:
    return _ok(await reviews.list_reviews(db, scope))


@router.post(collection, status_code=201)
async def open_review(db: Database, scope: Writer, key: RequestKey, body: OpenReview) -> Json:
    return _ok(await reviews.open_review(db, scope, key, body))


@router.get(review)
async def get_review(db: Database, scope: Reader, review_id: Id, known: Known = None) -> Json:
    row = await reviews.find(db, scope, review_id)
    return _ok(await feedback.detail(db, row, scope=scope, known=known))


@router.head(review + "/content", include_in_schema=False)
@router.get(review + "/content")
async def media(db: Database, scope: Reader, review_id: Id, request: Request) -> Response:
    row = await reviews.find(db, scope, review_id)
    return await reviews.content(db, scope.owner, row, request.headers.get("range"), request.method == "HEAD")


@router.get(review + "/poster")
async def review_poster(db: Database, scope: Reader, review_id: Id) -> Response:
    row = await reviews.find(db, scope, review_id)
    return await reviews.content(db, scope.owner, row, None, head=False, poster=True)


@router.post(review + "/notes", status_code=201)
async def add(db: Database, scope: Writer, key: RequestKey, review_id: Id, body: Note) -> Json:
    return _ok(await feedback.add(db, await reviews.find(db, scope, review_id, lock=True), key, body, scope=scope))


@router.post(review + "/notes/{note_id}/resolve")
async def resolve(db: Database, scope: Writer, review_id: Id, note_id: Id, body: Resolve) -> Json:
    return _ok(await feedback.resolve(db, scope, await reviews.find(db, scope, review_id, lock=True), note_id, body))


@router.get(review + "/compare/{other_id}")
async def compare(db: Database, scope: Reader, review_id: Id, other_id: Id) -> Json:
    return _ok(await reviews.compare(db, scope, await reviews.find(db, scope, review_id), await reviews.find(db, scope, other_id)))


@router.get(review + "/briefs")
async def briefs(db: Database, scope: Reader, review_id: Id) -> Json:
    return _ok(await studio_briefs.history(db, scope, review_id))


@router.post(review + "/briefs/save", status_code=201)
async def save_list(db: Database, scope: Writer, review_id: Id, key: RequestKey, body: studio_brief.Save) -> Json:
    return _ok(await studio_briefs.save(db, scope, review_id, key, body))


@router.post(review + "/briefs/quote")
async def estimate(db: Database, scope: Reader, review_id: Id, body: studio_brief.Selection) -> Json:
    return _ok(await studio_briefs.quote(db, scope, review_id, body))


@router.post(review + "/briefs", status_code=202)
async def prepare(db: Database, scope: Writer, review_id: Id, body: studio_brief.Dispatch, key: RequestKey, tasks: BackgroundTasks) -> Json:
    item, start = await studio_briefs.start(db, scope, review_id, key, body)
    if start:
        tasks.add_task(studio_jobs.run, scope.owner, scope.pid, item["id"], body)
    return _ok(item)


@router.get(review + "/publication")
async def publication(db: Database, scope: Reader, review_id: Id) -> Json:
    return _ok(await reviews.publication(db, scope, await reviews.find(db, scope, review_id)))


@router.post(review + "/decisions")
async def decide(db: Database, scope: Writer, review_id: Id, key: RequestKey, body: Decision) -> Json:
    return _ok(await reviews.decide(db, scope, await reviews.find(db, scope, review_id, lock=True), key, body))


@router.post(review + "/passes", status_code=201)
async def issue(db: Database, scope: Writer, review_id: Id, key: RequestKey, body: IssuePass) -> Json:
    return _ok(await feedback.issue(db, scope, await reviews.find(db, scope, review_id, lock=True), key, body))


@router.post(review + "/passes/{link_id}/revoke")
async def revoke(db: Database, scope: Writer, review_id: Id, link_id: Id) -> Json:
    return _ok(await feedback.revoke(db, scope, await reviews.find(db, scope, review_id, lock=True), link_id))


@router.get(visitor)
async def guest_screen(db: Database, link_id: Id, secret: ReviewKey, known: Known = None) -> Json:
    _, row, link = await feedback.guest(db, link_id, secret)
    return _ok(await feedback.detail(db, row, link=link, known=known))


@router.head(visitor + "/content", include_in_schema=False)
@router.get(visitor + "/content")
async def guest_media(db: Database, link_id: Id, secret: ReviewKey, request: Request) -> Response:
    owner, row, _ = await feedback.guest(db, link_id, secret)
    return await reviews.content(db, owner, row, request.headers.get("range"), request.method == "HEAD")


@router.post(visitor + "/notes", status_code=201)
async def guest_note(db: Database, link_id: Id, secret: ReviewKey, key: RequestKey, body: Note) -> Json:
    _, row, link = await feedback.guest(db, link_id, secret, write=True)
    return _ok(await feedback.add(db, row, key, body, link=link))
