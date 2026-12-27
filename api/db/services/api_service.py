# services_conversation_sqlalchemy.py

from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime
from typing import Any

from sqlalchemy import Text as SAText
from sqlalchemy import (
    asc,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.orm import Session
from sqlalchemy.sql import desc as sa_desc
from sqlalchemy.sql.elements import ColumnElement

from api.db.db_models import API4Conversation, APIToken, Dialog, Tenant
from api.db.services.common_service import CommonService
from common.constants import StatusEnum
from common.time_utils import current_timestamp, datetime_format


class APITokenService(CommonService):
    model = APIToken

    def __init__(self):
        super().__init__(APIToken)

    @classmethod
    def used(cls, db: Session, token: str) -> int:
        """
        等价：将 token 的 update_time / update_date 更新为当前时间。
        返回受影响行数。
        """
        current_ts = current_timestamp()
        current_date = datetime_format(datetime.now())
        stmt = (
            update(cls.model)
            .where(cls.model.token == token)
            .values(
                update_time=current_ts,
                update_date=current_date,
            )
        )
        res = db.execute(stmt)
        db.commit()
        return res.rowcount or 0

    @classmethod
    def delete_by_tenant_id(cls, db: Session, tenant_id: str) -> int:
        """根据tenant_id删除所有相关的API Token记录"""
        try:
            result = db.query(cls.model).filter(cls.model.tenant_id == tenant_id).delete(synchronize_session=False)
            db.commit()
            return result
        except Exception as e:
            db.rollback()
            raise e


class API4ConversationService(CommonService):
    model = API4Conversation
    _append_message_fields = {
        "name",
        "exp_user_id",
        "message",
        "reference",
        "tokens",
        "source",
        "dsl",
        "duration",
        "thumb_up",
        "errors",
    }
    _non_nullable_append_fields = {"tokens", "duration", "thumb_up"}
    _json_append_fields = {"message", "reference", "dsl"}

    def __init__(self):
        super().__init__(API4Conversation)

    @staticmethod
    def _normalize_query_date(value: str, *, is_end: bool = False) -> datetime:
        if "T" in value:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().replace(tzinfo=None)
        if len(value) == 10:
            suffix = "23:59:59" if is_end else "00:00:00"
            return datetime.strptime(f"{value} {suffix}", "%Y-%m-%d %H:%M:%S")
        return datetime.fromisoformat(value)

    # ---------- 辅助：字段选择 ----------
    @classmethod
    def _all_columns(cls) -> list[ColumnElement]:
        return list(cls.model.__table__.columns)

    @classmethod
    def _columns_excluding(cls, *names: str) -> list[ColumnElement]:
        excl = set(names)
        return [c for c in cls._all_columns() if c.name not in excl]

    # ---------- 列表分页 ----------
    @classmethod
    def get_list(
        cls,
        db: Session,
        dialog_id: str,
        tenant_id: str,  # 保留参数，若后续要按租户隔离可加 where 条件
        page_number: int,
        items_per_page: int,
        orderby: str,
        desc: bool,
        id: str | None = None,
        user_id: str | None = None,
        include_dsl: bool = True,
        keywords: str = "",
        from_date: str | None = None,
        to_date: str | None = None,
        exp_user_id: str | None = None,
        *,
        source: str | None = None,
    ) -> tuple[int, list[dict]]:
        """
        返回： (count, sessions_as_dicts)
        - include_dsl=False：会排除 dsl 列，降低负载
        - keywords: 对 message 文本做不区分大小写包含（如 message 是 JSON/Text 可按需调整）
        - from_date/to_date: 对 create_date 过滤（字符串或 iso/datetime 均可）
        """
        # 列选择
        fields = cls._all_columns() if include_dsl else cls._columns_excluding("dsl")

        base = select(*fields).where(cls.model.dialog_id == dialog_id)
        if source is not None:
            base = base.where(cls.model.source == source)

        if id:
            base = base.where(cls.model.id == id)
        if user_id:
            base = base.where(cls.model.user_id == user_id)

        if keywords:
            # Older exports can contain literal Unicode escapes, which
            # acquire another backslash when the JSONB is cast to text.
            term = keywords.lower()
            escaped = json.dumps(term, ensure_ascii=True)[1:-1]
            terms = dict.fromkeys((term, json.dumps(term, ensure_ascii=False)[1:-1], escaped, json.dumps(escaped)[1:-1]))
            message = func.lower(func.cast(cls.model.message, SAText))
            base = base.where(or_(*(message.contains(value, autoescape=True) for value in terms)))

        date_field = cls.model.update_date if orderby.startswith("update_") else cls.model.create_date
        if from_date:
            base = base.where(date_field >= cls._normalize_query_date(from_date))
        if to_date:
            base = base.where(date_field <= cls._normalize_query_date(to_date, is_end=True))
        if exp_user_id:
            base = base.where(cls.model.exp_user_id == exp_user_id)

        # 排序
        order_col = getattr(cls.model, orderby)
        base = base.order_by(sa_desc(order_col) if desc else asc(order_col), sa_desc(cls.model.id) if desc else asc(cls.model.id))

        # 统计总数
        total = db.execute(select(func.count()).select_from(base.subquery())).scalar_one()

        # 分页
        stmt = base.offset((page_number - 1) * items_per_page).limit(items_per_page)

        rows = db.execute(stmt).mappings().all()
        return total, [dict(r) for r in rows]

    @classmethod
    def get_names(cls, db: Session, dialog_id: str, exp_user_id: str) -> list[dict]:
        stmt = (
            select(cls.model.id, cls.model.name)
            .where(
                cls.model.dialog_id == dialog_id,
                cls.model.source == "agent",
                cls.model.exp_user_id == exp_user_id,
            )
            .order_by(sa_desc(cls.model.create_date))
        )
        rows = db.execute(stmt).mappings().all()
        return [dict(r) for r in rows]

    @classmethod
    def append_bot_turn(
        cls,
        db: Session,
        tenant_id: str,
        dialog_id: str,
        session_id: str,
        question: dict[str, Any],
        answer: dict[str, Any],
        reference: dict[str, Any],
    ) -> None:
        """Recheck access after generation and append to the latest committed history."""
        try:
            active = StatusEnum.VALID.value
            tenant = db.scalar(select(Tenant.id).where(Tenant.id == tenant_id, Tenant.status == active).with_for_update(read=True))
            dialog = db.scalar(select(Dialog.id).where(Dialog.id == dialog_id, Dialog.tenant_id == tenant_id, Dialog.status == active).with_for_update(read=True))
            if not tenant or not dialog:
                raise PermissionError("Authentication error: no access to this chatbot!")
            current = db.scalar(
                select(API4Conversation)
                .where(
                    API4Conversation.id == session_id,
                    API4Conversation.user_id == tenant_id,
                    API4Conversation.dialog_id == dialog_id,
                    or_(API4Conversation.source.is_(None), API4Conversation.source.in_(("", "none", "dialog"))),
                )
                .execution_options(populate_existing=True)
                .with_for_update()
            )
            if current is None:
                raise PermissionError("Authentication error: no access to this chatbot!")
            if (current.message is not None and not isinstance(current.message, list)) or (current.reference is not None and not isinstance(current.reference, list)):
                raise ValueError("Invalid chatbot history")
            current.message = [*(current.message or []), question, answer]
            current.reference = [*(current.reference or []), reference]
            current.round = (current.round or 0) + 1
            db.commit()
        except Exception:
            db.rollback()
            raise

    # ---------- 追加消息 & 自增轮次 ----------
    @classmethod
    def append_message(cls, db: Session, id: str, conversation: dict) -> int:
        """
        等价逻辑：
        1) 用最新的 conversation（包含 message/reference/dsl/errors 等）覆盖
        2) round = round + 1
        返回 1/0
        """
        obj = db.get(cls.model, id)
        if not obj:
            return 0

        # Only persist conversation payload fields. Avoid writing transient
        # SQLAlchemy defaults such as tokens=None over non-null database values.
        for k, v in conversation.items():
            if k not in cls._append_message_fields or not hasattr(obj, k):
                continue
            if k in cls._non_nullable_append_fields and v is None:
                continue
            if k in cls._json_append_fields and isinstance(v, (dict, list)):
                v = deepcopy(v)
            setattr(obj, k, v)

        # 轮次自增（处理 None）
        obj.round = (obj.round or 0) + 1

        db.add(obj)
        db.commit()
        return 1

    # ---------- 统计 ----------
    @classmethod
    def delete_by_dialog_ids(cls, db: Session, dialog_ids: list[str]) -> int:
        """根据对话ID列表删除所有相关的API会话记录"""
        try:
            result = db.query(cls.model).filter(cls.model.dialog_id.in_(dialog_ids)).delete(synchronize_session=False)
            db.commit()
            return result
        except Exception as e:
            db.rollback()
            raise e
