import base64
import json
import os
import re
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.common.exceptions import AdminException
from api.db.db_models import SystemSettings
from api.db.services.common_service import CommonService
from common.time_utils import current_timestamp, datetime_format


class SystemSettingsService(CommonService):
    model = SystemSettings

    def __init__(self):
        super().__init__(SystemSettings)

    @classmethod
    def get_by_name(cls, db: Session, name: str) -> list[SystemSettings]:
        stmt = select(cls.model).where(cls.model.name == name).order_by(cls.model.name.asc())
        return list(db.scalars(stmt).all())

    @classmethod
    def get_by_name_prefix(cls, db: Session, name_prefix: str) -> list[SystemSettings]:
        stmt = select(cls.model).where(cls.model.name.startswith(name_prefix, autoescape=True)).order_by(cls.model.name.asc())
        return list(db.scalars(stmt).all())

    @classmethod
    def update_by_name(cls, db: Session, name: str, data: dict) -> SystemSettings:
        data["update_time"] = current_timestamp()
        data["update_date"] = datetime_format(datetime.now())
        stmt = update(cls.model).where(cls.model.name == name).values(data)
        db.execute(stmt)
        db.commit()
        return SystemSettings(**data)

    @classmethod
    def get_record_count(cls, db: Session) -> int:
        stmt = select(cls.model)
        return len(list(db.scalars(stmt).all()))

    @staticmethod
    def validate_value(name: str, data_type: str, value: str) -> None:
        match data_type.lower():
            case "string":
                return
            case "integer" | "int":
                if not re.fullmatch(r"[+-]?[0-9]+", value):
                    raise AdminException(f"Invalid integer value for {name}")
            case "bool" | "boolean":
                if value not in {"true", "false"}:
                    raise AdminException(f"Invalid bool value for {name}: expected true or false")
            case "json":

                def reject_constant(constant: str) -> None:
                    raise ValueError(f"Invalid JSON constant: {constant}")

                try:
                    json.loads(value, parse_constant=reject_constant)
                except ValueError as exc:
                    raise AdminException(f"Invalid JSON value for {name}") from exc
            case _:
                raise AdminException(f"Unsupported data type for {name}: {data_type}")

    @staticmethod
    def infer_data_type(name: str) -> str:
        if name.startswith("sandbox."):
            return "json"
        if name.endswith(".enabled"):
            return "bool"
        return "string"

    @staticmethod
    def decode_name(encoded: str) -> str:
        try:
            raw = base64.b64decode(encoded, validate=True)
            name = raw.decode("utf-8")
        except ValueError as exc:
            raise AdminException("Invalid variable name") from exc
        if not name.strip() or "\x00" in name or len(name) > 128 or base64.b64encode(raw).decode("ascii") != encoded:
            raise AdminException("Invalid variable name")
        return name

    @staticmethod
    def secret_name(name: str) -> bool:
        return any(part in name.lower() for part in ("password", "passwd", "secret", "token", "credential", "api_key", "private_key", "access_key"))

    @staticmethod
    def environments() -> list[dict[str, str | None]]:
        defaults = {"DOC_ENGINE": None, "DEFAULT_SUPERUSER_EMAIL": "admin@datav.com", "DB_TYPE": "postgresql", "DEVICE": "cpu", "STORAGE_IMPL": "MINIO"}
        return [{"env": key, "value": os.getenv(key, default)} for key, default in defaults.items()]

    @classmethod
    async def read_variables(cls, db: AsyncSession, name: str | None) -> list[dict[str, str]]:
        stmt = select(SystemSettings).order_by(SystemSettings.name)
        if name is None:
            rows = (await db.scalars(stmt)).all()
        else:
            rows = (await db.scalars(stmt.where(SystemSettings.name == name))).all()
            if not rows:
                rows = (await db.scalars(stmt.where(SystemSettings.name.startswith(name, autoescape=True)))).all()
            if not rows:
                raise AdminException("Variable not found")
        result = []
        for row in rows:
            value = row.value
            if row.name.lower().startswith("sandbox.") and row.data_type.lower() == "json":
                value = "{}"
            if cls.secret_name(row.name):
                value = ""
            result.append({"name": row.name, "setting_type": "config", "data_type": row.data_type, "value": value})
        return result

    @classmethod
    async def write_variable(cls, db: AsyncSession, name: str, value: str) -> None:
        if name.lower().startswith("auth.feishu."):
            raise AdminException("Feishu login settings are managed through /auth/feishu")
        row = await db.get(SystemSettings, name)
        kind = row.data_type if row else cls.infer_data_type(name)
        cls.validate_value(name, kind, value)
        if row is None:
            db.add(SystemSettings(name=name, value=value, source="admin", data_type=kind))
        else:
            row.value = value
            row.update_time = current_timestamp()
            row.update_date = datetime.now()
        await db.flush()
