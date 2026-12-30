from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session
from sqlalchemy.sql.functions import func

from api.db.db_models import MCPServer
from api.db.services.common_service import CommonService
from api.utils.pagination_utils import validate_pagination


class MCPServerService(CommonService):
    """Service class for managing MCP server related database operations.

    This class extends CommonService to provide specialized functionality for MCP server management,
    including MCP server creation, updates, and deletions.

    Attributes:
        model: The MCPServer model class for database operations.
    """

    model = MCPServer

    @classmethod
    def get_servers(
        cls, db: Session, tenant_id: str, id_list: list[str] | None, page_number: int, items_per_page: int, orderby: str, desc: bool, keywords: str | None
    ) -> tuple[list[dict[str, Any]], int]:
        """Count the visible selection and read only its requested page."""
        validate_pagination(page_number, items_per_page)
        fields = (cls.model.id, cls.model.name, cls.model.server_type, cls.model.url, cls.model.description, cls.model.variables, cls.model.update_date)
        query = db.query(*fields).filter(cls.model.tenant_id == tenant_id)
        if id_list:
            query = query.filter(cls.model.id.in_(id_list))
        if keywords:
            query = query.filter(func.lower(cls.model.name).contains(keywords.lower()))
        total = query.count()
        column = getattr(cls.model, orderby)
        query = query.order_by(column.desc() if desc else column.asc())
        if orderby != "id":
            query = query.order_by(cls.model.id.desc() if desc else cls.model.id.asc())
        records = query.offset((page_number - 1) * items_per_page).limit(items_per_page).all()
        return [dict(row._mapping) for row in records], total

    @classmethod
    def get_by_name_and_tenant(cls, db: Session, name: str, tenant_id: str) -> tuple[bool, MCPServer | None]:
        server = db.query(cls.model).filter_by(name=name, tenant_id=tenant_id).first()
        return server is not None, server

    @classmethod
    def claim_name(cls, db: Session, name: str, tenant_id: str) -> bool:
        """Serialize name changes after discovery, within the write transaction."""
        db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": f"mcp:{tenant_id}:{name}"})
        return not cls.get_by_name_and_tenant(db, name=name, tenant_id=tenant_id)[0]

    @classmethod
    def delete_by_tenant_id(cls, db: Session, tenant_id: str) -> int:
        """根据tenant_id删除所有相关的MCP服务器配置记录"""
        try:
            result = db.query(cls.model).filter(cls.model.tenant_id == tenant_id).delete(synchronize_session=False)
            db.commit()
            return result
        except Exception as e:
            db.rollback()
            raise e
