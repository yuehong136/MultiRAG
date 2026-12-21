"""A shared branch is a narrow capability. Never substitute a caller for the project owner."""

import hmac
from dataclasses import dataclass
from datetime import UTC, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import Select, and_, func, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from api.db import UserTenantRole
from api.db.db_models import StudioAsset, StudioBranch, StudioCheckout, StudioJob, StudioMember, StudioProject, StudioReview, StudioReviewNote, StudioRevision, Tenant, User, UserTenant
from api.db.services.artwork_store import digest, now
from api.db.services.studio_store import Actor, Json, asset_view, branch_view, etag_match, project_view, replay, required, revision_view
from api.media.studio_collaboration import Admit, Checkout
from api.media.studio_protocol import Cut, StudioError
from common.app_config import get_app_config

WINDOW = timedelta(seconds=120)


def shared_tenants() -> frozenset[str]:
    """The inbox spans project owners, independently of the viewer's personal workspace."""
    config = get_app_config().creative_studio
    limited = [group for group in (config.enabled, config.production, config.collaboration) if "*" not in group]
    return limited[0].intersection(*limited[1:]) if limited else frozenset({"*"})


def enabled(owner: Actor) -> bool:
    allowed = shared_tenants()
    return owner.tenant_id in allowed or "*" in allowed


def _available(db_type: type[User]) -> tuple[Any, ...]:
    return (db_type.status == "1", db_type.is_active.is_(True), db_type.is_authenticated.is_(True), db_type.is_anonymous.is_(False))


def _joined() -> Select[tuple[UserTenant, User]]:
    return select(UserTenant, User).join(User, User.id == UserTenant.user_id).where(*_available(User), UserTenant.status == "1", UserTenant.role.in_([UserTenantRole.ADMIN, UserTenantRole.NORMAL]))


async def check_owner(db: AsyncSession, owner: Actor) -> None:
    valid = (
        select(User.id)
        .join(UserTenant, User.id == UserTenant.user_id)
        .join(Tenant, Tenant.id == UserTenant.tenant_id)
        .where(User.id == owner.owner_id, *_available(User), UserTenant.tenant_id == owner.tenant_id, UserTenant.role == UserTenantRole.OWNER, UserTenant.status == "1", Tenant.status == "1")
    )
    if not enabled(owner) or not await db.scalar(valid):
        raise StudioError("studio_not_found", 404)


async def nickname(db: AsyncSession, uid: str) -> str:
    return str(await db.scalar(select(User.nickname).where(User.id == uid)) or "").strip()[:100] or "·"


@dataclass(frozen=True, slots=True)
class Access:
    owner: Actor
    pid: str
    branch: StudioBranch
    uid: str
    role: str
    grant_id: str | None = None

    @property
    def bid(self) -> str:
        return self.branch.id

    def require(self, *rights: str) -> None:
        if self.role != "owner" and self.role not in rights:
            raise StudioError("team_permission", 403)

    def fields(self, key: str, fp: str) -> Json:
        return {**self.owner.fields(key, fp), "project_id": self.pid, "branch_id": self.bid}

    async def head(self, db: AsyncSession) -> StudioRevision:
        return await required(db, self.owner.rows(StudioRevision).where(StudioRevision.branch_id == self.bid, StudioRevision.number == self.branch.head))


def _grants(user_id: str) -> Select[tuple[StudioMember]]:
    return (
        select(StudioMember)
        .join(UserTenant, and_(UserTenant.id == StudioMember.membership_id, UserTenant.user_id == StudioMember.user_id, UserTenant.tenant_id == StudioMember.tenant_id))
        .where(StudioMember.user_id == user_id, StudioMember.revoked_at.is_(None), UserTenant.status == "1", UserTenant.role.in_([UserTenantRole.ADMIN, UserTenantRole.NORMAL]))
    )


async def access(db: AsyncSession, user: Actor, pid: str, bid: str, *, write: bool = False) -> Access:
    # The logged-in personal tenant can differ from the project tenant. Only server-side
    # membership evidence may supply the latter. Re-read grants after the project lock.
    q = select(StudioProject).where(StudioProject.id == pid)
    if not enabled(user):
        q = q.where(StudioProject.owner_id != user.owner_id)
    if write:
        q = q.where((StudioProject.owner_id == user.owner_id) | StudioProject.id.in_(_grants(user.owner_id).where(StudioMember.branch_id == bid).with_only_columns(StudioMember.project_id)))
    project = await required(db, q, lock=write)
    owner = Actor(project.tenant_id, project.owner_id)
    if not enabled(owner):
        raise StudioError("studio_not_found", 404)
    if owner == user:
        return Access(owner, pid, await owner.branch(db, pid, bid, lock=write), user.owner_id, "owner")
    await check_owner(db, owner)
    grants = _grants(user.owner_id).where(StudioMember.project_id == pid, StudioMember.branch_id == bid, StudioMember.owner_id == owner.owner_id, StudioMember.tenant_id == owner.tenant_id)
    membership = await required(db, grants, lock=write)
    return Access(owner, pid, await owner.branch(db, pid, bid, lock=write), user.owner_id, membership.role, membership.id)


async def inbox(db: AsyncSession, user: Actor) -> Json:
    tenants = shared_tenants()
    if not tenants:
        return {"items": []}
    # Match list_reviews ordering. An invitation to review opens a fixed screening,
    # which need not be a delivery of the latest branch revision.
    latest = (
        select(
            StudioReview.id.label("review_id"),
            StudioReview.kind,
            StudioReview.title.label("review_title"),
            StudioReview.manifest["number"].as_integer().label("number"),
            StudioReview.manifest["frames"].as_integer().label("frames"),
            StudioReview.state,
            StudioJob.result["poster"]["sha256"].as_string().is_not(None).label("preview"),
        )
        .outerjoin(
            StudioJob,
            and_(
                StudioReview.kind == "review",
                StudioJob.id == StudioReview.media_id,
                StudioJob.tenant_id == StudioReview.tenant_id,
                StudioJob.owner_id == StudioReview.owner_id,
                StudioJob.project_id == StudioReview.project_id,
                StudioJob.revision_id == StudioReview.revision_id,
            ),
        )
        .where(
            StudioReview.tenant_id == StudioMember.tenant_id,
            StudioReview.owner_id == StudioMember.owner_id,
            StudioReview.project_id == StudioMember.project_id,
            StudioReview.branch_id == StudioMember.branch_id,
        )
        .order_by(StudioReview.created_at.desc(), StudioReview.id.desc())
        .limit(1)
        .correlate(StudioMember)
        .lateral()
    )
    pending = (
        select(func.count())
        .select_from(StudioReviewNote)
        .where(
            StudioReviewNote.review_id == latest.c.review_id,
            StudioReviewNote.tenant_id == StudioMember.tenant_id,
            StudioReviewNote.owner_id == StudioMember.owner_id,
            StudioReviewNote.branch_id == StudioMember.branch_id,
            StudioReviewNote.thread_id.is_(None),
            StudioReviewNote.resolved_at.is_(None),
        )
        .correlate(StudioMember, latest)
        .scalar_subquery()
    )
    q = (
        _grants(user.owner_id)
        .join(StudioProject, and_(StudioProject.id == StudioMember.project_id, StudioProject.tenant_id == StudioMember.tenant_id, StudioProject.owner_id == StudioMember.owner_id))
        .join(StudioBranch, and_(StudioBranch.project_id == StudioProject.id, StudioBranch.id == StudioMember.branch_id))
        .join(User, User.id == StudioMember.owner_id)
        .join(Tenant, Tenant.id == StudioMember.tenant_id)
        .where(
            *_available(User),
            Tenant.status == "1",
            select(UserTenant.id)
            .where(UserTenant.user_id == StudioMember.owner_id, UserTenant.tenant_id == StudioMember.tenant_id, UserTenant.status == "1", UserTenant.role == UserTenantRole.OWNER)
            .correlate(StudioMember)
            .exists(),
        )
        .outerjoin(latest, true())
        .add_columns(StudioProject, StudioBranch, User.nickname, latest, pending.label("pending"))
        .order_by(StudioBranch.updated_at.desc(), StudioMember.id)
        .limit(100)
    )
    # Filter before pagination so recently disabled owners do not hide valid grants.
    if "*" not in tenants:
        q = q.where(StudioMember.tenant_id.in_(tenants))
    items: list[Json] = []
    for row in await db.execute(q):
        member, project, branch, author = row[:4]
        screening = None
        if row.review_id:
            screening = {
                "id": row.review_id,
                "kind": row.kind,
                "number": row.number,
                "state": row.state,
                "title": row.review_title,
                "frames": row.frames,
                "poster": row.kind == "board" or row.preview,
                "open": row.pending,
            }
        items.append({"project": project_view(project), "branch": branch_view(branch), "role": member.role, "author": author, "screening": screening})
    return {"items": items}


async def directory(db: AsyncSession, a: Access, search: str) -> Json:
    a.require()
    query = _joined().where(UserTenant.tenant_id == a.owner.tenant_id, User.id != a.uid)
    if search.strip():
        query = query.where(User.nickname.icontains(search.strip(), autoescape=True))
    rows = (await db.execute(query.order_by(User.nickname, User.id).limit(41))).all()
    return {"items": [{"id": u.id, "name": u.nickname} for _, u in rows[:40]], "more": len(rows) > 40}


def _members(a: Access) -> Select[tuple[StudioMember]]:
    return a.owner.rows(StudioMember).where(StudioMember.project_id == a.pid, StudioMember.branch_id == a.bid)


def _checkout(owner: Actor, bid: str) -> Select[tuple[StudioCheckout]]:
    return owner.rows(StudioCheckout).where(StudioCheckout.branch_id == bid)


def _holds(row: StudioCheckout, uid: str, proof: str | None) -> bool:
    return row.holder_id == uid and bool(proof) and hmac.compare_digest(row.fingerprint, digest(proof))


async def enforce(db: AsyncSession, owner: Actor, bid: str, uid: str, proof: str | None) -> None:
    lease = await db.scalar(_checkout(owner, bid).where(StudioCheckout.expires_at > now()))
    if lease and not _holds(lease, uid, proof):
        raise StudioError("sequence_held", 409)
    if not lease and (proof or owner.owner_id != uid):
        raise StudioError("checkout_expired", 409)


async def overview(db: AsyncSession, a: Access) -> Json:
    row = await db.scalar(_checkout(a.owner, a.bid).where(StudioCheckout.expires_at > now()))
    members = []
    if a.role == "owner":
        rows = await db.execute(_members(a).outerjoin(User, User.id == StudioMember.user_id).add_columns(User.nickname).where(StudioMember.revoked_at.is_(None)).order_by(StudioMember.created_at))
        active = set(
            await db.scalars(_joined().where(UserTenant.tenant_id == a.owner.tenant_id, UserTenant.id.in_(_members(a).with_only_columns(StudioMember.membership_id))).with_only_columns(UserTenant.id))
        )
        members = [{"id": m.id, "user_id": m.user_id, "name": name or "·", "role": m.role, "active": m.membership_id in active} for m, name in rows]
    return {
        "role": a.role,
        "head": a.branch.head,
        "branch": a.branch.title,
        "project": (await a.owner.project(db, a.pid)).title,
        "members": members,
        "checkout": None if not row else {"id": row.id, "name": await nickname(db, row.holder_id), "mine": row.holder_id == a.uid, "expires_at": row.expires_at.astimezone(UTC)},
        "server_time": now(),
    }


async def admit(db: AsyncSession, a: Access, key: str, body: Admit) -> Json:
    a.require()
    fp = digest(body.model_dump())
    old = await db.scalar(_members(a).where(StudioMember.request_id == key))
    if old:
        replay(old, fp)
        if old.revoked_at:
            raise StudioError("grant_revoked", 409)
        return await overview(db, a)
    member = await db.scalar(_joined().where(User.id == body.user_id, UserTenant.tenant_id == a.owner.tenant_id).with_for_update())
    if not member or body.user_id == a.uid:
        raise StudioError("member_missing", 404)
    active = _members(a).where(StudioMember.revoked_at.is_(None))
    if await db.scalar(active.where(StudioMember.user_id == body.user_id)) or (await db.scalar(select(func.count()).select_from(active.subquery())) or 0) >= 64:
        raise StudioError("member_conflict", 409)
    db.add(StudioMember(**a.fields(key, fp), membership_id=member.id, user_id=member.user_id, role=body.role))
    await db.commit()
    return await overview(db, a)


async def revoke(db: AsyncSession, a: Access, grant_id: str) -> Json:
    a.require()
    row = await required(db, _members(a).where(StudioMember.id == grant_id), lock=True)
    if not row.revoked_at:
        row.revoked_at = now()
        lease = await db.scalar(_checkout(a.owner, a.bid).where(StudioCheckout.holder_id == row.user_id))
        if lease:
            await db.delete(lease)
        await db.commit()
    return await overview(db, a)


async def checkout(db: AsyncSession, a: Access, body: Checkout, match: str | None) -> Json:
    a.require("editor")
    row = await db.scalar(_checkout(a.owner, a.bid).with_for_update())
    stamp = now()
    if body.action == "acquire":
        etag_match(await a.head(db), match)
        if row and row.expires_at > stamp:
            if not _holds(row, a.uid, body.proof):
                raise StudioError("sequence_held", 409)
        else:
            if row:
                await db.delete(row)
                await db.flush()
            db.add(StudioCheckout(**a.fields(uuid4().hex, digest(body.proof)), holder_id=a.uid, expires_at=stamp + WINDOW))
    elif not row or row.id != body.checkout_id:
        raise StudioError("checkout_expired", 409)
    elif body.action == "break":
        a.require()
        await db.delete(row)
    elif not _holds(row, a.uid, body.proof):
        raise StudioError("sequence_held", 409)
    elif body.action == "release":
        await db.delete(row)
    else:
        if row.expires_at <= stamp:
            raise StudioError("checkout_expired", 409)
        row.expires_at = stamp + WINDOW
    await db.commit()
    return await overview(db, a)


async def visible(db: AsyncSession, a: Access) -> set[str]:
    a.require("editor")
    # No branch histories, orphaned private assets or other branches. A contribution
    # may be used again even before the editor has saved a new version.
    uploads = a.owner.rows(StudioAsset).where(StudioAsset.project_id == a.pid, StudioAsset.origin["branch"].as_string() == a.bid)
    return Cut.model_validate((await a.head(db)).document).media() | set(await db.scalars(uploads.with_only_columns(StudioAsset.id)))


def proxy_view(asset: StudioAsset) -> Json:
    row = asset_view(asset)
    row["variants"] = [v for v in row["variants"] if v != "original"]
    row["origin"] = {"kind": asset.origin["kind"]}
    row["digest"] = asset.files["proxy"]["sha256"]
    row["size"] = asset.files["proxy"]["bytes"]
    return row


async def snapshot(db: AsyncSession, a: Access) -> Json:
    ids = await visible(db, a)
    head = revision_view(await a.head(db))
    head["parent_id"] = None
    head.pop("impact", None)
    return {
        "project": project_view(await a.owner.project(db, a.pid)),
        "branches": [branch_view(a.branch)],
        "revision": head,
        "assets": [proxy_view(x) for x in (await a.owner.assets(db, a.pid, ids)).values()],
        "history": [{k: v for k, v in head.items() if k != "document"}],
    }


async def authorize_edit(db: AsyncSession, a: Access, document: Cut) -> None:
    a.require("editor")
    if not document.media() <= await visible(db, a):
        raise StudioError("source_missing", 404)
    current = Cut.model_validate((await a.head(db)).document)
    # Locks are set or lifted by the owner. impact() also protects their media,
    # positions and contents, including ripple edits from earlier in the cut.
    for source, target in ((current.clips, document.clips), (current.audio, document.audio), (current.board.layers, document.board.layers)):
        if {item.id for item in source if item.locked} != {item.id for item in target if item.locked}:
            raise StudioError("placement_locked", 409)
