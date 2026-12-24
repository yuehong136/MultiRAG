import json
import logging
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing
from copy import deepcopy
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.db.db_models import API4Conversation, Conversation, Dialog
from api.db.services.api_service import API4ConversationService
from api.db.services.common_service import CommonService
from api.db.services.dialog_service import DialogService, async_chat, chat
from api.utils.chat_json import sanitize_chat_json
from common.constants import StatusEnum
from common.misc_utils import get_uuid
from core.prompts.generator import chunks_format


def _conversation_to_dict(conversation: Any) -> dict[str, Any]:
    if hasattr(conversation, "to_dict"):
        return conversation.to_dict()
    return {
        "id": conversation.id,
        "dialog_id": conversation.dialog_id,
        "name": conversation.name,
        "message": conversation.message,
        "reference": conversation.reference,
        "user_id": conversation.user_id,
        "create_time": conversation.create_time,
        "create_date": conversation.create_date,
        "update_time": conversation.update_time,
        "update_date": conversation.update_date,
    }


class ConversationService(CommonService):
    model = Conversation

    @classmethod
    def get_for_update(cls, db: Session, chat_id: str, session_id: str) -> Conversation | None:
        """Serialize read-modify-write operations on a session's JSON history."""
        return db.scalar(select(Conversation).where(Conversation.dialog_id == chat_id, Conversation.id == session_id).with_for_update().execution_options(populate_existing=True))

    @classmethod
    async def delete_with_runtime_uploads(cls, db: AsyncSession, *, tenant_id: str, chat_id: str, session_id: str, owner_id: str) -> bool:
        from api.db.services.runtime_attachment_service import RuntimeAttachmentService

        return await RuntimeAttachmentService.delete_session(db, tenant_id=tenant_id, chat_id=chat_id, session_id=session_id, owner_id=owner_id)

    @classmethod
    def get_list(
        cls, db: Session, dialog_id: str, page_number: int, items_per_page: int, orderby: str, is_desc: bool, id: str | None = None, name: str | None = None, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        stmt = select(cls.model).where(cls.model.dialog_id == dialog_id)

        if id:
            stmt = stmt.where(cls.model.id == id)
        if name:
            stmt = stmt.where(cls.model.name == name)
        if user_id:
            stmt = stmt.where(cls.model.user_id == user_id)
        if not hasattr(cls.model, orderby):
            raise ValueError(f"'{orderby}' is not a valid attribute of '{cls.model.__name__}'")
        order_col = getattr(cls.model, orderby)
        stmt = stmt.order_by(order_col.desc() if is_desc else order_col.asc(), cls.model.id.desc() if is_desc else cls.model.id.asc())

        # page_size=0 follows the REST API convention of disabling pagination.
        if items_per_page > 0:
            stmt = stmt.offset((page_number - 1) * items_per_page).limit(items_per_page)

        results = db.scalars(stmt).all()
        return [_conversation_to_dict(item) for item in results]

    @classmethod
    def get_all_conversation_by_dialog_ids(cls, db: Session, dialog_ids: list[str]) -> list[dict]:
        """根据对话ID列表批量查询所有会话记录，使用分页避免内存溢出"""
        if not dialog_ids:
            return []

        stmt = select(cls.model).where(cls.model.dialog_id.in_(dialog_ids)).order_by(cls.model.create_time.asc())

        offset, limit = 0, 100
        res = []

        while True:
            try:
                s_batch = db.scalars(stmt.offset(offset).limit(limit)).all()

                if not s_batch:
                    break

                res.extend(_conversation_to_dict(session) for session in s_batch)
                offset += limit
            except Exception:
                logging.exception("Failed to get conversations for dialog_ids at offset %d", offset)
                break

        return res


def structure_answer(conv: Any, ans: dict[str, Any], message_id: str, session_id: str | None) -> dict[str, Any]:
    # A streaming provider can reuse the same reference for multiple events.
    # Project and sanitize only the public copy, including its stored positions.
    source = ans["reference"]
    reference = dict(source) if isinstance(source, dict) else {}
    reference["chunks"] = chunks_format(reference)
    reference = sanitize_chat_json(reference)
    ans = {**ans, "reference": reference, "id": message_id, "session_id": session_id}
    is_final = ans.get("final", True)

    if not conv:
        return ans

    content = ans["answer"]
    if ans.get("start_to_think"):
        content = "<think>"
    elif ans.get("end_to_think"):
        content = "</think>"

    if not conv.message:
        conv.message = []
    if not conv.message or conv.message[-1].get("role", "") != "assistant":
        conv.message.append({"role": "assistant", "content": content, "created_at": time.time(), "id": message_id})
    else:
        if is_final:
            if ans.get("answer"):
                conv.message[-1] = {"role": "assistant", "content": ans["answer"], "created_at": time.time(), "id": message_id}
            else:
                conv.message[-1]["created_at"] = time.time()
                conv.message[-1]["id"] = message_id
        else:
            conv.message[-1]["content"] = (conv.message[-1].get("content") or "") + content
            conv.message[-1]["created_at"] = time.time()
            conv.message[-1]["id"] = message_id
    if conv.reference:
        should_update_reference = is_final or bool(reference.get("chunks")) or bool(reference.get("doc_aggs"))
        if should_update_reference:
            conv.reference[-1] = reference
    return ans


def completion(db: Session, tenant_id: str, chat_id: str, question: str | None, name: str = "New session", session_id: str | None = None, stream: bool | None = True, **kwargs: Any) -> Iterator[Any]:
    assert name, "`name` can not be empty."
    dia = DialogService.query(db, id=chat_id, tenant_id=tenant_id, status=StatusEnum.VALID.value)
    assert dia, "You do not own the chat."

    if not session_id:
        session_id = get_uuid()
        conv = {
            "id": session_id,
            "dialog_id": chat_id,
            "name": name,
            "message": [{"role": "assistant", "content": dia[0].prompt_config.get("prologue"), "created_at": time.time()}],
            "user_id": kwargs.get("user_id", ""),
        }
        ConversationService.save(db, **conv)
        if stream:
            yield (
                "data:"
                + json.dumps(
                    {"code": 0, "message": "", "data": {"answer": conv["message"][0]["content"], "reference": {}, "audio_binary": None, "id": None, "session_id": session_id}}, ensure_ascii=False
                )
                + "\n\n"
            )
            yield "data:" + json.dumps({"code": 0, "message": "", "data": True}, ensure_ascii=False) + "\n\n"
            return
        else:
            answer = {"answer": conv["message"][0]["content"], "reference": {}, "audio_binary": None, "id": None, "session_id": session_id}
            yield answer
            return

    conv = ConversationService.query(db, id=session_id, dialog_id=chat_id)
    if not conv:
        raise LookupError("Session does not exist")

    conv = conv[0]
    msg = []
    question = {"content": question, "role": "user", "id": str(uuid4())}

    # Propagate runtime attachments so downstream chat flow can resolve file content.
    if isinstance(kwargs.get("files"), list) and kwargs["files"]:
        question["files"] = kwargs["files"]

    conv.message.append(question)
    for m in conv.message:
        if m["role"] == "system":
            continue
        if m["role"] == "assistant" and not msg:
            continue
        msg.append(m)
    message_id = msg[-1].get("id")
    dia = DialogService.get_by_id(db, conv.dialog_id)

    kb_ids = kwargs.get("kb_ids", [])
    dia.kb_ids = list(set(dia.kb_ids + kb_ids))
    if not conv.reference:
        conv.reference = []
    conv.message.append({"role": "assistant", "content": "", "id": message_id})
    conv.reference.append({"chunks": [], "doc_aggs": []})

    kwargs["session_id"] = session_id
    kwargs["trace_user_id"] = tenant_id
    if stream:
        try:
            for ans in chat(dia, msg, db, True, **kwargs):
                ans = structure_answer(conv, ans, message_id, session_id)
                yield "data:" + json.dumps({"code": 0, "data": ans}, ensure_ascii=False) + "\n\n"
            ConversationService.update_by_id(db, conv.id, conv.to_dict())
        except Exception as e:
            yield "data:" + json.dumps({"code": 500, "message": str(e), "data": {"answer": "**ERROR**: " + str(e), "reference": []}}, ensure_ascii=False) + "\n\n"
        yield "data:" + json.dumps({"code": 0, "data": True}, ensure_ascii=False) + "\n\n"

    else:
        answer = None
        for ans in chat(dia, msg, db, False, **kwargs):
            answer = structure_answer(conv, ans, message_id, session_id)
            ConversationService.update_by_id(db, conv.id, conv.to_dict())
            break
        yield answer


async def async_completion(
    db: AsyncSession, tenant_id: str, chat_id: str, question: str | None, name: str = "New session", session_id: str | None = None, stream: bool | None = True, **kwargs: Any
) -> AsyncIterator[Any]:
    """异步版本的 completion(AsyncSession;遗留同步 service 经 run_sync 桥接)"""
    assert name, "`name` can not be empty."
    dia = await db.run_sync(lambda s: DialogService.query(s, id=chat_id, tenant_id=tenant_id, status=StatusEnum.VALID.value))  # TODO(async-phase4)
    assert dia, "You do not own the chat."

    if not session_id:
        session_id = get_uuid()
        conv = {
            "id": session_id,
            "dialog_id": chat_id,
            "name": name,
            "message": [{"role": "assistant", "content": dia[0].prompt_config.get("prologue"), "created_at": time.time()}],
            "user_id": kwargs.get("user_id", ""),
        }
        await db.run_sync(lambda s: ConversationService.save(s, **conv))  # TODO(async-phase4)
        if stream:
            yield (
                "data:"
                + json.dumps(
                    {"code": 0, "message": "", "data": {"answer": conv["message"][0]["content"], "reference": {}, "audio_binary": None, "id": None, "session_id": session_id}}, ensure_ascii=False
                )
                + "\n\n"
            )
            yield "data:" + json.dumps({"code": 0, "message": "", "data": True}, ensure_ascii=False) + "\n\n"
            return
        else:
            answer = {"answer": conv["message"][0]["content"], "reference": {}, "audio_binary": None, "id": None, "session_id": session_id}
            yield answer
            return

    conv = await db.run_sync(lambda s: ConversationService.query(s, id=session_id, dialog_id=chat_id))  # TODO(async-phase4)
    if not conv:
        raise LookupError("Session does not exist")

    conv = conv[0]
    msg = []
    question = {"content": question, "role": "user", "id": str(uuid4())}

    # Propagate runtime attachments so downstream chat flow can resolve file content.
    if isinstance(kwargs.get("files"), list) and kwargs["files"]:
        question["files"] = kwargs["files"]

    conv.message.append(question)
    for m in conv.message:
        if m["role"] == "system":
            continue
        if m["role"] == "assistant" and not msg:
            continue
        msg.append(m)
    message_id = msg[-1].get("id")
    dia = await db.run_sync(lambda s: DialogService.get_by_id(s, conv.dialog_id))  # TODO(async-phase4)

    kb_ids = kwargs.get("kb_ids", [])
    dia.kb_ids = list(set(dia.kb_ids + kb_ids))
    if not conv.reference:
        conv.reference = []
    conv.message.append({"role": "assistant", "content": "", "id": message_id})
    conv.reference.append({"chunks": [], "doc_aggs": []})

    kwargs["session_id"] = session_id
    kwargs["trace_user_id"] = tenant_id
    if stream:
        try:
            async with aclosing(async_chat(dia, msg, db, True, **kwargs)) as answers:
                async for ans in answers:
                    ans = structure_answer(conv, ans, message_id, session_id)
                    yield "data:" + json.dumps({"code": 0, "data": ans}, ensure_ascii=False) + "\n\n"
            await db.run_sync(lambda s: ConversationService.update_by_id(s, conv.id, conv.to_dict()))  # TODO(async-phase4)
        except Exception as e:
            yield "data:" + json.dumps({"code": 500, "message": str(e), "data": {"answer": "**ERROR**: " + str(e), "reference": []}}, ensure_ascii=False) + "\n\n"
        yield "data:" + json.dumps({"code": 0, "data": True}, ensure_ascii=False) + "\n\n"

    else:
        answer = None
        async for ans in async_chat(dia, msg, db, False, **kwargs):
            answer = structure_answer(conv, ans, message_id, session_id)
            await db.run_sync(lambda s: ConversationService.update_by_id(s, conv.id, conv.to_dict()))  # TODO(async-phase4)
            break
        yield answer


def validate_iframe_access(db: Session, dialog_id: str, tenant_id: str, session_id: str | None = None) -> tuple[Dialog, API4Conversation | None]:
    """Resolve the token-owned chatbot and session before execution or mutation."""
    dia = DialogService.get_by_id(db, dialog_id)
    conv = None
    if dia and tenant_id and dia.tenant_id == tenant_id and dia.status == StatusEnum.VALID.value:
        if not session_id:
            return dia, None
        conv = API4ConversationService.get_by_id(db, session_id)
        if conv and conv.dialog_id == dialog_id and conv.user_id == tenant_id and getattr(conv, "source", None) in (None, "", "none", "dialog"):
            return dia, conv
    logging.getLogger(__name__).warning("Denied chatbot access: tenant_id=%s dialog_id=%s session_id=%s", tenant_id, dialog_id, session_id)
    raise PermissionError("Authentication error: no access to this chatbot!")


def iframe_completion(db: Session, dialog_id: str, question: str | None, session_id: str | None = None, stream: bool | None = True, *, tenant_id: str, **kwargs: Any) -> Iterator[Any]:
    dia, existing_conv = validate_iframe_access(db, dialog_id, tenant_id, session_id)
    if not session_id:
        session_id = get_uuid()
        initial_conv: dict[str, Any] = {
            "id": session_id,
            "dialog_id": dialog_id,
            "user_id": tenant_id,
            "message": [{"role": "assistant", "content": dia.prompt_config["prologue"], "created_at": time.time()}],
        }
        API4ConversationService.save(db, **initial_conv)
        yield (
            "data:"
            + json.dumps(
                {"code": 0, "message": "", "data": {"answer": initial_conv["message"][0]["content"], "reference": {}, "audio_binary": None, "id": None, "session_id": session_id}}, ensure_ascii=False
            )
            + "\n\n"
        )
        yield "data:" + json.dumps({"code": 0, "message": "", "data": True}, ensure_ascii=False) + "\n\n"
        return
    assert existing_conv is not None
    # Keep runtime JSON mutations outside the request's identity map. Model
    # resolution can autoflush reads before the final answer is ready to commit.
    conv = API4Conversation(**deepcopy(existing_conv.to_dict()))
    conv.message = conv.message or []
    messages = conv.message
    question_message = {"role": "user", "content": question, "id": str(uuid4())}

    # Propagate runtime attachments so downstream chat flow can resolve file content.
    if isinstance(kwargs.get("files"), list) and kwargs["files"]:
        question_message["files"] = kwargs["files"]

    messages.append(question_message)

    msg = []
    for m in messages:
        if m["role"] == "system":
            continue
        if m["role"] == "assistant" and not msg:
            continue
        msg.append(m)
    if not msg[-1].get("id"):
        msg[-1]["id"] = get_uuid()
    message_id = msg[-1]["id"]

    conv.reference = deepcopy(conv.reference or [])
    conv.reference.append({"chunks": [], "doc_aggs": []})

    kwargs["session_id"] = session_id
    kwargs["trace_user_id"] = tenant_id
    if stream:
        try:
            for ans in chat(dia, msg, db, True, **kwargs):
                ans = structure_answer(conv, ans, message_id, session_id)
                yield "data:" + json.dumps({"code": 0, "message": "", "data": ans}, ensure_ascii=False) + "\n\n"
            API4ConversationService.append_message(db, conv.id, conv.to_dict())
        except Exception as e:
            yield "data:" + json.dumps({"code": 500, "message": str(e), "data": {"answer": "**ERROR**: " + str(e), "reference": []}}, ensure_ascii=False) + "\n\n"
        yield "data:" + json.dumps({"code": 0, "message": "", "data": True}, ensure_ascii=False) + "\n\n"

    else:
        answer = None
        for ans in chat(dia, msg, db, False, **kwargs):
            answer = structure_answer(conv, ans, message_id, session_id)
            API4ConversationService.append_message(db, conv.id, conv.to_dict())
            break
        yield answer


async def async_iframe_completion(
    db: AsyncSession, dialog_id: str, question: str | None, session_id: str | None = None, stream: bool | None = True, *, tenant_id: str, **kwargs: Any
) -> AsyncIterator[Any]:
    """异步版本的 iframe_completion(AsyncSession;遗留同步 service 经 run_sync 桥接)"""
    dia, existing_conv = await db.run_sync(lambda s: validate_iframe_access(s, dialog_id, tenant_id, session_id))  # TODO(async-phase4)
    if not session_id:
        session_id = get_uuid()
        initial_conv: dict[str, Any] = {
            "id": session_id,
            "dialog_id": dialog_id,
            "user_id": tenant_id,
            "message": [{"role": "assistant", "content": dia.prompt_config["prologue"], "created_at": time.time()}],
        }
        await db.run_sync(lambda s: API4ConversationService.save(s, **initial_conv))  # TODO(async-phase4)
        yield (
            "data:"
            + json.dumps(
                {"code": 0, "message": "", "data": {"answer": initial_conv["message"][0]["content"], "reference": {}, "audio_binary": None, "id": None, "session_id": session_id}}, ensure_ascii=False
            )
            + "\n\n"
        )
        yield "data:" + json.dumps({"code": 0, "message": "", "data": True}, ensure_ascii=False) + "\n\n"
        return
    assert existing_conv is not None
    # Keep runtime JSON mutations outside the request's identity map. Model
    # resolution can autoflush reads before the final answer is ready to commit.
    conv = API4Conversation(**deepcopy(existing_conv.to_dict()))
    conv.message = conv.message or []
    messages = conv.message
    question_message = {"role": "user", "content": question, "id": str(uuid4())}

    # Propagate runtime attachments so downstream chat flow can resolve file content.
    if isinstance(kwargs.get("files"), list) and kwargs["files"]:
        question_message["files"] = kwargs["files"]

    messages.append(question_message)

    msg = []
    for m in messages:
        if m["role"] == "system":
            continue
        if m["role"] == "assistant" and not msg:
            continue
        msg.append(m)
    if not msg[-1].get("id"):
        msg[-1]["id"] = get_uuid()
    message_id = msg[-1]["id"]

    conv.reference = deepcopy(conv.reference or [])
    conv.reference.append({"chunks": [], "doc_aggs": []})

    kwargs["session_id"] = session_id
    kwargs["trace_user_id"] = tenant_id
    if stream:
        try:
            async with aclosing(async_chat(dia, msg, db, True, **kwargs)) as answers:
                async for ans in answers:
                    ans = structure_answer(conv, ans, message_id, session_id)
                    yield "data:" + json.dumps({"code": 0, "message": "", "data": ans}, ensure_ascii=False) + "\n\n"
            await db.run_sync(lambda s: API4ConversationService.append_message(s, conv.id, conv.to_dict()))  # TODO(async-phase4)
        except Exception as e:
            yield "data:" + json.dumps({"code": 500, "message": str(e), "data": {"answer": "**ERROR**: " + str(e), "reference": []}}, ensure_ascii=False) + "\n\n"
        yield "data:" + json.dumps({"code": 0, "message": "", "data": True}, ensure_ascii=False) + "\n\n"

    else:
        answer = None
        async for ans in async_chat(dia, msg, db, False, **kwargs):
            answer = structure_answer(conv, ans, message_id, session_id)
            await db.run_sync(lambda s: API4ConversationService.append_message(s, conv.id, conv.to_dict()))  # TODO(async-phase4)
            break
        yield answer
