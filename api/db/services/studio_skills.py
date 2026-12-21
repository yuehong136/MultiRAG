"""Studio's reusable methods contain no media, grants, runtime input or project handles."""

from datetime import UTC

from sqlalchemy import Select, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from api.db import UserTenantRole
from api.db.db_models import StudioShoot, StudioSkill, Tenant, User, UserTenant
from api.db.services import studio_adapters, studio_team
from api.db.services.artwork_store import digest
from api.db.services.studio_store import Actor, Json, replay, required
from api.media.studio_direction import Direction
from api.media.studio_protocol import StudioError
from api.media.studio_recipe import BUILTINS, Edition, Package, Recipe, Rehearse, route
from api.media.studio_skill_compile import compile_trial, verify_trial
from common.app_config import get_app_config


def enabled(actor: Actor) -> bool:
    allowed = get_app_config().creative_studio.skills
    return actor.allowed() and (actor.tenant_id in allowed or "*" in allowed)


def require(actor: Actor) -> None:
    if not enabled(actor):
        raise StudioError("skills_disabled", 403)


def _available(actor: Actor) -> Select[tuple[StudioSkill]]:
    """Only the newest edition may be shared. Filter visibility AFTER finding the head."""
    newer = aliased(StudioSkill)
    flags = get_app_config().creative_studio.skills
    allowed = studio_team.shared_tenants()
    joined = (
        select(UserTenant.tenant_id)
        .join(Tenant, Tenant.id == UserTenant.tenant_id)
        .where(
            UserTenant.user_id == actor.owner_id,
            UserTenant.status == "1",
            Tenant.status == "1",
            UserTenant.role.in_([UserTenantRole.ADMIN, UserTenantRole.NORMAL]),
        )
    )
    for scope in (flags, allowed):
        if "*" not in scope:
            joined = joined.where(UserTenant.tenant_id.in_(scope))
    authors = (
        select(User.id)
        .join(UserTenant, UserTenant.user_id == User.id)
        .where(User.id == UserTenant.tenant_id, UserTenant.status == "1", UserTenant.role == UserTenantRole.OWNER, User.status == "1", User.is_active.is_(True))
    )
    own = and_(StudioSkill.tenant_id == actor.tenant_id, StudioSkill.owner_id == actor.owner_id)
    shared = and_(StudioSkill.visibility == "team", StudioSkill.owner_id == StudioSkill.tenant_id, StudioSkill.tenant_id.in_(joined), StudioSkill.owner_id.in_(authors))
    return select(StudioSkill).where(or_(own, shared), ~select(newer.id).where(newer.series_id == StudioSkill.series_id, newer.number > StudioSkill.number).exists())


def _package(item: StudioSkill) -> Package:
    return Package.model_validate({"schema_version": "cairvo-skill/1", "title": item.title, "recipe": item.recipe})


def _view(item: StudioSkill, actor: Actor) -> Json:
    mine = (item.tenant_id, item.owner_id) == (actor.tenant_id, actor.owner_id)
    # Bindings belong to the runner. Never show another workspace's registration or instance.
    binding = {k: item.binding[k] for k in ("id", "name", "instance", "provider")} if item.binding and mine else None
    return {
        "id": item.id,
        "series_id": item.series_id,
        "number": item.number,
        "mine": mine,
        "visibility": item.visibility,
        "package": _package(item).model_dump(),
        "binding": binding,
        "created_at": item.created_at.astimezone(UTC),
    }


async def _evidence(db: AsyncSession, actor: Actor, ids: list[str]) -> dict[str, Json]:
    if not ids:
        return {}
    source = StudioShoot.scope["skill"]["id"].astext
    runs = actor.rows(StudioShoot).where(StudioShoot.approval_id.is_not(None), StudioShoot.state == "complete", source.in_(ids))
    rows = await db.execute(runs.with_only_columns(source, func.count(), func.count(func.distinct(StudioShoot.project_id)), func.max(StudioShoot.created_at)).group_by(source))
    return {key: {"completed": count, "projects": projects, "last": last.astimezone(UTC)} for key, count, projects, last in rows}


async def shelf(db: AsyncSession, actor: Actor, before: str | None = None) -> Json:
    require(actor)
    query = _available(actor)
    if before:
        cursor = await required(db, query.where(StudioSkill.id == before))
        query = query.where(or_(StudioSkill.created_at < cursor.created_at, and_(StudioSkill.created_at == cursor.created_at, StudioSkill.id < cursor.id)))
    rows = list(await db.scalars(query.order_by(StudioSkill.created_at.desc(), StudioSkill.id.desc()).limit(61)))
    page = rows[:60]
    keys = [item.id for item in page] + ([] if before else list(BUILTINS))
    bindings = {m["id"]: m for m in await studio_adapters.catalog(db, actor, with_endpoint=True)} if any(r.binding for r in page) else {}
    needs_binding = []
    for row in page:
        if row.binding:
            live = bindings.get(row.binding["id"])
            if row.owner_id != actor.owner_id or not live or any(live.get(k) != v for k, v in row.binding.items()) or route(_package(row).recipe) not in live["routes"]:
                needs_binding.append(row.id)
    return {
        "needs_binding": needs_binding,
        "items": [_view(item, actor) for item in page],
        "builtins": {} if before else {name: recipe.model_dump() for name, recipe in BUILTINS.items()},
        "evidence": await _evidence(db, actor, keys),
        "next": page[-1].id if len(rows) > 60 else None,
        "can_share": actor.owner_id == actor.tenant_id and studio_team.enabled(actor),
    }


async def editions(db: AsyncSession, actor: Actor, series_id: str, before: int | None = None) -> Json:
    require(actor)
    query = actor.rows(StudioSkill).where(StudioSkill.series_id == series_id)
    if before is not None:
        query = query.where(StudioSkill.number < before)
    rows = list(await db.scalars(query.order_by(StudioSkill.number.desc()).limit(31)))
    if not rows:
        raise StudioError("studio_not_found", 404)
    return {"items": [_view(r, actor) for r in rows[:30]], "next": rows[29].number if len(rows) > 30 else None, "evidence": await _evidence(db, actor, [r.id for r in rows[:30]])}


async def source(db: AsyncSession, actor: Actor, series_id: str, edition_id: str) -> Json:
    """Resolve the exact recipe behind a receipt, without treating its stamp as a grant."""
    require(actor)
    latest = await required(db, _available(actor).where(StudioSkill.series_id == series_id))
    if latest.id == edition_id:
        selected = latest
    else:
        # An owner can compare any previous version with the head, including a
        # retirement. Team readers may only see the currently shared edition.
        selected = await required(db, actor.rows(StudioSkill).where(StudioSkill.series_id == series_id, StudioSkill.id == edition_id))
    return {"latest": _view(latest, actor), "selected": _view(selected, actor), "evidence": await _evidence(db, actor, [edition_id])}


async def _binding(db: AsyncSession, actor: Actor, body: Edition) -> Json | None:
    if not body.model_id:
        return None
    models = await studio_adapters.catalog(db, actor, with_endpoint=True)
    for item in models:
        if item["id"] == body.model_id and route(body.package.recipe) in item["routes"]:
            return {k: item[k] for k in ("id", "name", "instance", "provider", "endpoint")}
    raise StudioError("route_unavailable", 409)


async def write(db: AsyncSession, actor: Actor, key: str, body: Edition | None, series_id: str | None = None, match: str | None = None) -> Json:
    require(actor)
    if bool(series_id) != bool(match):
        raise StudioError("revision_required", 428)
    # A stable per-author mutex serializes retries even for the first edition.
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended("studio-skill:" + actor.tenant_id + actor.owner_id, 0))))
    fp = digest([series_id, match, body.model_dump() if body else None])
    if prior := await db.scalar(actor.rows(StudioSkill).where(StudioSkill.request_id == key)):
        replay(prior, fp)
        return _view(prior, actor)
    previous = None
    if series_id:
        await required(db, actor.rows(StudioSkill).where(StudioSkill.id == series_id), lock=True)
        previous = await required(db, actor.rows(StudioSkill).where(StudioSkill.series_id == series_id).order_by(StudioSkill.number.desc()).limit(1))
        if match != f'"{previous.id}"':
            raise StudioError("skill_changed", 412)
    visibility: str
    if body:
        if body.visibility == "team":
            await studio_team.check_owner(db, actor)
        label, visibility, recipe = body.package.title, body.visibility, body.package.recipe.model_dump()
        binding = await _binding(db, actor, body)
        if previous and (previous.title, previous.visibility, previous.recipe, previous.binding) == (label, visibility, recipe, binding):
            raise StudioError("skill_unchanged", 409)
    elif previous and previous.visibility != "retired":
        label, visibility, recipe, binding = previous.title, "retired", previous.recipe, previous.binding
    else:
        raise StudioError("skill_retired", 409)
    data = actor.fields(key, fp)
    row = StudioSkill(**data, series_id=series_id or data["id"], number=previous.number + 1 if previous else 1, title=label, visibility=visibility, recipe=recipe, binding=binding)
    db.add(row)
    await db.commit()
    return _view(row, actor)


async def resolve(db: AsyncSession, actor: Actor, key: str, model_id: str | None, *, pin: bool = False) -> tuple[Recipe, Json]:
    require(actor)
    if builtin := BUILTINS.get(key):
        return builtin, {"id": key, "series_id": None, "number": 1, "title": None, "tool": builtin.tool}
    row = await required(db, _available(actor).where(StudioSkill.id == key))
    if pin:
        # Lock the stable root, then re-read the head after any concurrent retirement.
        await db.scalar(select(StudioSkill.id).where(StudioSkill.id == row.series_id).with_for_update(read=True))
        if not await db.scalar(_available(actor).where(StudioSkill.id == key)):
            raise StudioError("skill_changed", 409)
    if row.visibility == "retired":
        raise StudioError("skill_retired", 409)
    recipe = _package(row).recipe
    if row.binding and ((row.tenant_id, row.owner_id) != (actor.tenant_id, actor.owner_id) or row.binding["id"] != model_id):
        raise StudioError("skill_rebind", 409)
    return recipe, {"id": row.id, "series_id": row.series_id, "number": row.number, "title": row.title, "tool": recipe.tool}


async def direction(db: AsyncSession, actor: Actor, request: Rehearse) -> Direction:
    recipe, _ = await resolve(db, actor, request.skill.source, request.model_id)
    return compile_trial(recipe, request)


async def stamp(db: AsyncSession, actor: Actor, spec: Direction, plan: Json, config: Json) -> Json:
    assert spec.skill
    recipe, identity = await resolve(db, actor, spec.skill.source, spec.model_id, pin=True)
    verify_trial(recipe, spec)
    if spec.model_id and identity["series_id"]:
        row = await required(db, actor.rows(StudioSkill).where(StudioSkill.id == identity["id"]))
        actual = {
            "id": spec.model_id,
            "name": plan["model"],
            "provider": plan["provider"],
            "instance": plan["instance"],
            "endpoint": digest([config["instance_id"], config.get("api_base"), config.get("region")]),
        }
        if actual != row.binding:
            raise StudioError("skill_rebind", 409)
    if recipe.tool in ("camera/1", "choreo/1", "animate/1") and (plan["track"] != "v1" or spec.frames < 2):
        raise StudioError("frame_range")
    return identity
