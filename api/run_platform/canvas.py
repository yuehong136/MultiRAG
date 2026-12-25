"""Resolve Canvas provenance and aliases without opening the v1 execution path."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, TypeVar
from uuid import uuid4

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import AgentExecutionOrigin, API4Conversation, Base, MCPServer, UserCanvas, UserCanvasVersion
from api.db.run_models import CanvasScope, Run
from api.db.services.agent_execution_service import snapshot_digest
from api.run_platform.access import Access, Action, Resource
from api.run_platform.commands import CanvasTarget, Refused, hidden, unavailable

_T = TypeVar("_T", bound=Base)


async def fetch(db: AsyncSession, model: type[_T], identifier: str, *, lock: bool, write: bool = False) -> _T:
    # Serialize scope writers with FOR NO KEY UPDATE. A concurrent Run
    # terminal update can still recheck its scope FK (FOR KEY SHARE) before
    # releasing the Run row. FOR UPDATE on the scope would deadlock there.
    mode = {"read": not write, "key_share": model is CanvasScope and write}
    row = await db.get(model, identifier, populate_existing=True, with_for_update=mode if lock else None)
    if row is None:
        hidden()
    return row


def conflict() -> Refused:
    return Refused(409, "TARGET_REVISION_CONFLICT")


@dataclass(frozen=True, slots=True)
class Source:
    canvas: UserCanvas
    origin: dict[str, Any]
    snapshot: dict[str, Any]
    scope: CanvasScope | None
    history_key: str
    # Earlier turns that a new Run would have to know about.
    spoken: bool = False

    @property
    def digest(self) -> str:
        return snapshot_digest({"origin": self.origin, "graph": self.snapshot})

    async def bind_scope(self, db: AsyncSession, access: Access, revision: int) -> CanvasScope:
        if self.scope is None:
            tenant = self.canvas.user_id
            # A losing concurrent insert must re-read the winner under lock.
            await db.execute(
                insert(CanvasScope)
                .values(
                    id=uuid4().hex,
                    tenant_id=tenant,
                    history_key=self.history_key,
                    agent_id=self.canvas.id,
                    actor_ref=access.actor_ref,
                    history_revision=0,
                    origin=self.origin,
                )
                .on_conflict_do_nothing(constraint="uq_canvas_run_history")
            )
            row = await db.scalar(
                select(CanvasScope).where(CanvasScope.tenant_id == tenant, CanvasScope.history_key == self.history_key).with_for_update(key_share=True).execution_options(populate_existing=True)
            )
            if row is None:
                unavailable()
        else:
            row = self.scope
        if row.frozen or row.actor_ref != access.actor_ref or row.agent_id != self.canvas.id or row.origin != self.origin or row.history_revision != revision:
            raise conflict()
        return row


async def server_urls(db: AsyncSession, server_ids: set[str]) -> dict[str, str]:
    """Where these MCP servers are now. A deleted one is left out."""
    if not server_ids:
        return {}
    return {row.id: row.url for row in await db.execute(select(MCPServer.id, MCPServer.url).where(MCPServer.id.in_(server_ids)))}


async def _legacy(
    db: AsyncSession, access: Access, canvas: UserCanvas, thread: str, *, lock: bool, owner: str, action: Action, run_id: str | None, proof_only: bool
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    session = await fetch(db, API4Conversation, thread, lock=lock)
    origin = await fetch(db, AgentExecutionOrigin, thread, lock=lock)
    if session.source != "agent" or session.dialog_id != canvas.id or origin.agent_id != canvas.id or origin.tenant_id != canvas.user_id or not origin.platform_user_id:
        hidden()
    await access.require(db, Resource(canvas.user_id, canvas.id, origin.execution_mode, owner, run_id, origin.platform_user_id), action, lock=lock)
    if not isinstance(origin.snapshot_dsl, dict) or snapshot_digest(origin.snapshot_dsl) != origin.snapshot_digest:
        hidden()
    if origin.execution_mode != "published" or not origin.agent_revision_id:
        raise conflict()
    if proof_only:
        return {"mode": "published", "revision": origin.agent_revision_id, "session": thread}, origin.snapshot_dsl, False
    # No claiming an open, failed or ambiguous legacy wait. A draft is reached
    # only by its private workspace alias, never by importing an old replica.
    messages = session.message or []
    try:
        runtime = json.loads(session.dsl) if isinstance(session.dsl, str) else session.dsl
    except ValueError:
        raise conflict() from None
    if (
        session.errors
        or not isinstance(messages, list)
        or (messages and (not isinstance(messages[-1], dict) or messages[-1].get("role") != "assistant" or messages[-1].get("runtime_pause")))
        or not isinstance(runtime, dict)
        or runtime.get("path")
    ):
        raise conflict()
    return (
        {
            "mode": "published",
            "revision": origin.agent_revision_id,
            "session": thread,
            "history": snapshot_digest({"messages": messages, "runtime": runtime}),
        },
        origin.snapshot_dsl,
        # The greeting of a new session is not a turn, and v1 keeps it out of the runtime too.
        len(messages) > 1 or bool(runtime.get("history")),
    )


async def _scope(db: AsyncSession, tenant: str, target: CanvasTarget, *, lock: bool) -> CanvasScope | None:
    if target.mode == "published":
        return None
    selector = CanvasScope.history_key == f"draft:{target.id}"
    if target.thread_id is not None:
        selector = or_(CanvasScope.id == target.thread_id, CanvasScope.history_key == f"session:{target.thread_id}")
    query = select(CanvasScope).where(CanvasScope.tenant_id == tenant, selector).order_by(CanvasScope.id).execution_options(populate_existing=True)
    rows = (await db.scalars(query.with_for_update(key_share=True) if lock else query)).all()
    if len(rows) > 1:
        unavailable()
    if rows and rows[0].agent_id != target.id:
        hidden()
    return rows[0] if rows else None


async def source_for(
    db: AsyncSession,
    access: Access,
    target: CanvasTarget,
    *,
    lock: bool,
    action: Action = "message",
    run: Run | None = None,
    new_history: str = "",
    proof_only: bool = False,
) -> Source:
    """Lock scope -> source/authorization -> Run. Never resolve a 'latest' release."""
    tenant = await db.scalar(select(UserCanvas.user_id).where(UserCanvas.id == target.id))
    if not tenant or len(tenant) > 32:
        hidden()
    scope = await fetch(db, CanvasScope, run.scope_id, lock=lock, write=True) if run else await _scope(db, tenant, target, lock=lock)
    if scope and (scope.agent_id != target.id or scope.tenant_id != tenant or (run and (run.tenant_id != tenant or scope.actor_ref != run.actor_ref))):
        hidden()
    canvas = await fetch(db, UserCanvas, target.id, lock=lock)
    if canvas.user_id != tenant:
        hidden()
    origin: dict[str, Any] = scope.origin if scope else {"mode": target.mode, "revision": target.revision}
    thread = origin.get("session") if scope else target.thread_id
    owner = scope.actor_ref if scope else access.actor_ref
    run_id = run.id if run else None
    snapshot = canvas.dsl
    spoken = False
    if thread:
        origin, snapshot, spoken = await _legacy(db, access, canvas, thread, lock=lock, owner=owner, action=action, run_id=run_id, proof_only=proof_only)
        if scope and proof_only:
            if any(scope.origin.get(k) != v for k, v in origin.items()):
                hidden()
            origin = scope.origin
    else:
        await access.require(db, Resource(tenant, canvas.id, origin["mode"], owner, run_id), action, lock=lock)
    if origin["mode"] == "published":
        published = await fetch(db, UserCanvasVersion, origin["revision"], lock=lock)
        if not published.release or published.user_canvas_id != target.id or not isinstance(published.dsl, dict):
            hidden()
        if not thread:
            snapshot = published.dsl
        # Existing sessions use the checked AgentExecutionOrigin snapshot.
        # Canvas.reset() expands it, so the raw release is not byte-identical.
        history = f"session:{thread}" if thread else f"published:{new_history}"
    elif origin["mode"] == "draft":
        history = f"draft:{canvas.id}"
    else:
        hidden()
    if not isinstance(snapshot, dict) or (scope is not None and scope.origin != origin):
        raise conflict()
    return Source(canvas, origin, snapshot, scope, scope.history_key if scope else history, spoken)


async def existing(db: AsyncSession, access: Access, run_id: str, action: Action, *, lock: bool, proof_only: bool = False) -> tuple[Run, Source]:
    run = await fetch(db, Run, run_id, lock=False)
    target = CanvasTarget.model_validate(run.target)
    source = await source_for(db, access, target, lock=lock, action=action, run=run, proof_only=proof_only or action in {"cancel", "read"})
    if lock:
        run = await fetch(db, Run, run_id, lock=True, write=True)
    return run, source
