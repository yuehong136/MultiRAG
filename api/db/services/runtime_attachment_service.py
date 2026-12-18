"""Session-scoped deletion of trusted runtime files, without a global GC job."""

import asyncio
import re
from typing import Any

from sqlalchemy import cast, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.db_models import AgentExecutionOrigin, API4Conversation, Conversation, Dialog, ImageBatch, VideoJob
from api.db.services.file_service import FileService

# Where an Agent session keeps the note of what its tools made in a run: beside the answer, or beside the user
# input of an attempt that failed. Not "files": those are what a user attached, and are shown as attachments.
GENERATED_FILES = "generated_files"
_FILE_KEYS = ("files", GENERATED_FILES)


class RuntimeAttachmentService:
    @staticmethod
    async def lock_owner(db: AsyncSession, owner_id: str) -> None:
        await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"runtime-upload-cleanup:{owner_id}", 0))))

    @staticmethod
    def retire_batch(batch: ImageBatch) -> list[str]:
        """Erase gallery contents, preserving only a tombstone to stop paid replays."""
        ids = [*batch.input_ids, *(item["id"] for item in batch.images)]
        if batch.mask_file_id:
            ids.append(batch.mask_file_id)
        batch.prompt, batch.params, batch.input_ids, batch.mask_file_id, batch.images = "", {}, [], None, []
        batch.chat_id, batch.session_id, batch.error_code, batch.state = None, None, None, "removed"
        batch.upstream_id, batch.next_poll_at = None, None
        return ids

    @staticmethod
    def upload_locations(messages: Any, owner_id: str) -> list[str]:
        """Treat persisted message metadata as hints, never as storage authority."""
        locations: dict[str, None] = {}
        for message in messages if isinstance(messages, list) else []:
            if not isinstance(message, dict):
                continue
            for key in _FILE_KEYS:
                for file in message[key] if isinstance(message.get(key), list) else []:
                    if not isinstance(file, dict) or file.get("created_by") != owner_id:
                        continue
                    location = file.get("id")
                    if isinstance(location, str) and re.fullmatch(r"[0-9a-f]{32}", location):
                        locations[location] = None
        return list(locations)

    @staticmethod
    async def _has_other_reference(db: AsyncSession, session_id: str, location: str, owner_id: str) -> bool:
        # Look at identifiers only, including nested Agent file inputs. Do not
        # infer namespace authority from another session's client-written JSON.
        path = cast("$.** ? (@.id == $attachment || @.file_id == $attachment)", JSONPATH)
        variables = cast({"attachment": location}, JSONB)
        if await db.scalar(select(Conversation.id).where(Conversation.id != session_id, func.jsonb_path_exists(Conversation.message, path, variables)).limit(1)):
            return True
        if await db.scalar(select(VideoJob.id).where(VideoJob.scope == "platform", VideoJob.owner_id == owner_id, VideoJob.frame_id == location).limit(1)):
            return True
        if await db.scalar(
            select(ImageBatch.id)
            .where(
                ImageBatch.state != "removed",
                ImageBatch.owner_id == owner_id,
                or_(ImageBatch.mask_file_id == location, ImageBatch.input_ids.contains([location]), ImageBatch.images.contains([{"id": location}])),
            )
            .limit(1)
        ):
            return True
        return (
            await db.scalar(
                select(API4Conversation.id)
                .where(API4Conversation.id != session_id, or_(func.jsonb_path_exists(API4Conversation.message, path, variables), func.jsonb_path_exists(API4Conversation.dsl, path, variables)))
                .limit(1)
            )
            is not None
        )

    @classmethod
    async def _remove_unreferenced(cls, db: AsyncSession, session_id: str, messages: Any, owner_id: str) -> None:
        """Remove what this session alone refers to in one owner's namespace; raise unless that is confirmed."""
        await cls.remove_unreferenced(db, owner_id, cls.upload_locations(messages, owner_id), session_id)

    @classmethod
    async def remove_unreferenced(cls, db: AsyncSession, owner_id: str, candidates: list[str], session_id: str = "") -> None:
        locations = []
        for location in dict.fromkeys(candidates):
            if not await cls._has_other_reference(db, session_id, location, owner_id):
                locations.append(location)
        cleanup = asyncio.create_task(asyncio.to_thread(FileService.remove_runtime_uploads, owner_id, locations))
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            # A cancelled HTTP request must not leave a deletion thread
            # running after its transaction/namespace lock is released.
            await FileService._drain_runtime_task(cleanup)
            raise

    @classmethod
    async def delete_session(cls, db: AsyncSession, *, tenant_id: str, chat_id: str, session_id: str, owner_id: str) -> bool:
        """Commit SQL deletion only after confirmed cleanup of this owner's uploads."""
        try:
            # Serialize concurrent deletions in the same upload namespace, so
            # the final session sees earlier committed removals of shared refs.
            await cls.lock_owner(db, owner_id)
            conversation = await db.scalar(
                select(Conversation)
                .join(Dialog, Dialog.id == Conversation.dialog_id)
                .where(Conversation.id == session_id, Conversation.dialog_id == chat_id, Dialog.tenant_id == tenant_id)
                .with_for_update(of=Conversation)
                .execution_options(populate_existing=True)
            )
            if conversation is None:
                await db.rollback()
                return False
            locations = cls.upload_locations(conversation.message, owner_id)
            batches = await db.scalars(select(ImageBatch).where(ImageBatch.owner_id == owner_id, ImageBatch.session_id == session_id, ImageBatch.chat_id == chat_id).with_for_update())
            for batch in batches:
                if batch.saved:
                    batch.chat_id, batch.session_id = None, None
                else:
                    locations.extend(cls.retire_batch(batch))
            await db.flush()
            await cls.remove_unreferenced(db, owner_id, locations, session_id)
            await db.delete(conversation)
            await db.commit()
            return True
        except BaseException:
            await db.rollback()
            raise

    @classmethod
    async def delete_agent_session(cls, db: AsyncSession, *, agent_id: str, agent_owner_id: str, session_id: str, deleter_id: str) -> bool:
        """Delete an Agent session once the runtime files it alone refers to are confirmed gone.

        Those are what its users attached and what its tools made for them. Whose namespace they are in is what
        the server recorded: the user the session's execution origin names, or the Agent's owner for a run made
        with the owner's credential; and the caller's own, who may remove what they put there. A file another
        user left in a session with no recorded origin stays.
        """
        try:
            origin_user = await db.scalar(select(AgentExecutionOrigin.platform_user_id).where(AgentExecutionOrigin.id == session_id, AgentExecutionOrigin.agent_id == agent_id))
            # One order for every caller, so two deletions never wait on each other's namespace.
            owner_ids = sorted({origin_user or agent_owner_id, deleter_id})
            for owner_id in owner_ids:
                await cls.lock_owner(db, owner_id)
            session = await db.scalar(
                select(API4Conversation)
                .where(API4Conversation.id == session_id, API4Conversation.dialog_id == agent_id, API4Conversation.source == "agent")
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if session is None:
                await db.rollback()
                return False
            for owner_id in owner_ids:
                await cls._remove_unreferenced(db, session_id, session.message, owner_id)
            await db.delete(session)
            await db.commit()
            return True
        except BaseException:
            await db.rollback()
            raise

    @classmethod
    async def delete_agent_sessions(cls, db: AsyncSession, *, agent_id: str, agent_owner_id: str, deleter_id: str) -> int:
        """Delete every session of an Agent, each with its own confirmed cleanup and commit.

        Nothing can open or delete a session once its Agent is gone, so the Agent's deletion comes after this.
        A cleanup that cannot be confirmed stops here: the sessions before it are gone, the rest and the Agent
        remain, and deleting the Agent again goes on from there.
        """
        try:
            session_ids = list(await db.scalars(select(API4Conversation.id).where(API4Conversation.dialog_id == agent_id, API4Conversation.source == "agent").order_by(API4Conversation.id)))
        finally:
            await db.rollback()
        deleted = 0
        for session_id in session_ids:
            deleted += await cls.delete_agent_session(db, agent_id=agent_id, agent_owner_id=agent_owner_id, session_id=session_id, deleter_id=deleter_id)
        return deleted
