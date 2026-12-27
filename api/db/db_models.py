import functools
import hashlib
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from datetime import date as calendar_date
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Float, Integer, String, Text, create_engine, event, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import URL
from sqlalchemy.exc import DisconnectionError, OperationalError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncAttrs, AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.inspection import inspect as sa_inspect
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, object_session, sessionmaker, validates
from sqlalchemy.orm.attributes import get_history

from api.db import (
    EnterpriseSubjectState,
    ExternalIdentityState,
    IdentityEventReceiptState,
    IdentityProviderHealthState,
    UserAccountKind,
)

# from common.time_utils import current_timestamp, timestamp_to_date, date_string_to_timestamp
from api.db.model_contract import MODEL_TYPE_BITS
from common.config_utils import decrypt_database_config
from common.constants import MAXIMUM_TASK_PAGE_NUMBER, ParserType

DATABASE_TYPE = os.getenv("DB_TYPE", "postgresql")
DATABASE = decrypt_database_config(name=DATABASE_TYPE)
database_config = DATABASE


def build_database_url(db_config: dict[str, Any]) -> str:
    """
    使用 SQLAlchemy URL.create 构建连接串，避免手动拼接导致特殊字符解析错误。
    """
    drivername = str(db_config.get("name", "postgresql")).strip()
    drivername_lower = drivername.lower()

    if drivername_lower.startswith("sqlite"):
        sqlite_db = db_config.get("dbname") or db_config.get("database") or ":memory:"
        return URL.create(drivername="sqlite+pysqlite", database=str(sqlite_db)).render_as_string(hide_password=False)

    # OceanBase is MySQL-compatible; map to mysql+pymysql driver
    if drivername_lower == "oceanbase":
        drivername = "mysql+pymysql"
        drivername_lower = "mysql+pymysql"

    # PostgreSQL 统一走 psycopg3 驱动：同一驱动同时服务 create_engine 与
    # create_async_engine，共存迁移期只维护一套驱动行为差异
    if drivername_lower == "postgresql":
        drivername = "postgresql+psycopg"
        drivername_lower = "postgresql+psycopg"

    database = db_config.get("dbname") or db_config.get("database")
    if not database and drivername_lower.startswith("postgresql"):
        database = "postgres"

    port = db_config.get("port")
    if isinstance(port, str):
        port = port.strip() or None
    return URL.create(
        drivername=drivername,
        username=db_config.get("user"),
        password=db_config.get("password"),
        host=db_config.get("host"),
        port=int(port) if port is not None else None,
        database=database,
    ).render_as_string(hide_password=False)


DATABASE_URL = build_database_url(database_config)


def get_engine_config(db_config: dict[str, Any]) -> dict[str, Any]:
    """
    将配置文件中的数据库配置映射到 SQLAlchemy 引擎配置

    优化的连接池配置：
    - pool_pre_ping: 使用前自动检测连接是否存活（最关键）
    - pool_recycle: 定期回收连接，防止超过数据库超时时间
    - connect_args: 数据库特定的连接参数

    Args:
        db_config: 数据库配置字典

    Returns:
        SQLAlchemy 引擎配置字典
    """
    max_connections = db_config.get("max_connections", 100)
    stale_timeout = db_config.get("stale_timeout", 30)

    # 基础连接池配置
    engine_config = {
        # 连接池大小配置
        "pool_size": max_connections,  # 常驻连接数
        "max_overflow": max_connections // 2,  # 最大溢出连接数
        "pool_timeout": stale_timeout,  # 获取连接的超时时间（秒）
        # 连接健康检查（关键配置）
        "pool_pre_ping": True,  # 使用前自动ping检测连接
        # 连接回收配置
        "pool_recycle": min(stale_timeout * 60, 1800),  # 30分钟或配置值，防止连接超时
        # 日志配置
        "echo": False,  # 生产环境关闭SQL日志
        "echo_pool": False,  # 关闭连接池日志
    }

    # 根据数据库类型添加特定连接参数
    db_type = str(db_config.get("name", "postgresql")).lower().split("+", 1)[0]

    if db_type in ("mysql", "oceanbase"):
        # MySQL/OceanBase 特定配置（OceanBase 兼容 MySQL 协议）
        engine_config["connect_args"] = {
            "connect_timeout": 10,  # 连接超时（秒）
            "read_timeout": 30,  # 读取超时（秒）
            "write_timeout": 30,  # 写入超时（秒）
            "charset": "utf8mb4",
            "init_command": "SET time_zone = '+00:00'",
        }
    elif db_type == "postgresql":
        # PostgreSQL 特定配置
        engine_config["connect_args"] = {
            "connect_timeout": 10,  # 连接超时（秒）
            "options": "-c statement_timeout=30000 -c timezone=UTC",  # UTC wall-clock persistence
        }

    return engine_config


engine_config = get_engine_config(database_config)
engine_kwargs = dict(engine_config)
if str(database_config.get("name", "")).lower().startswith("postgresql"):
    # client_encoding 是 libpq 连接参数，经 connect_args 传递（psycopg3 方言
    # 不再接受 create_engine 级别的同名 kwarg）
    engine_kwargs.setdefault("connect_args", {})["client_encoding"] = "utf8"

engine = create_engine(DATABASE_URL, **engine_kwargs)


# ==================== 连接池事件监听器 ====================
# 用于监控和记录连接池状态


@event.listens_for(engine, "connect")
def receive_connect(dbapi_conn, connection_record):
    """
    连接建立时触发

    用于：
    - 记录新连接的创建
    - 设置连接级别的参数
    """
    connection_record.info["pid"] = os.getpid()
    logging.debug(f"[连接池] 新数据库连接已建立 | 进程PID: {os.getpid()}")


@event.listens_for(engine, "checkout")
def receive_checkout(dbapi_conn, connection_record, connection_proxy):
    """
    从连接池取出连接时触发

    用于：
    - 验证连接的有效性（pool_pre_ping 会在这之前自动检查）
    - 记录连接使用情况
    """
    pid = connection_record.info.get("pid")
    if pid != os.getpid():
        # 检测连接是否在不同进程中使用（多进程场景）
        logging.warning(f"[连接池] 连接跨进程使用 | 创建进程: {pid}, 当前进程: {os.getpid()}")
        # ⚠️ 关键：跨进程复用连接会导致连接异常/莫名断开。
        # 使用 SQLAlchemy 官方推荐的 invalidate() 方法使连接失效，
        # 连接池会自动丢弃该连接并新建连接（自愈机制）
        connection_record.invalidate()
        raise DisconnectionError(f"DB connection belongs to PID {pid}, cannot be used in PID {os.getpid()}")


@event.listens_for(engine, "checkin")
def receive_checkin(dbapi_conn, connection_record):
    """
    连接归还到池中时触发

    用于：
    - 清理连接状态
    - 确保连接处于干净状态
    """
    # 确保连接归还时没有未提交的事务
    try:
        if dbapi_conn.in_transaction:
            dbapi_conn.rollback()
            logging.warning("[连接池] 连接归还时存在未提交事务，已自动回滚")
    except Exception as e:
        logging.debug(f"[连接池] 连接状态检查: {e}")


@event.listens_for(engine, "close")
def receive_close(dbapi_conn, connection_record):
    """
    连接关闭时触发

    用于：
    - 记录连接关闭事件
    - 清理资源
    """
    logging.debug(f"[连接池] 数据库连接已关闭 | 进程PID: {os.getpid()}")


SessionLocal = sessionmaker(autocommit=False, autoflush=False, expire_on_commit=False, bind=engine)


# ==================== 异步引擎（纯异步改造 Phase 0 基建） ====================
# 同一 URL、同一 psycopg3 驱动同时服务同步与异步引擎；池参数与 libpq 连接参数
# 复用同步侧配置。仅 PostgreSQL 后端构建（pymysql/pysqlite 无异步支持，
# asyncmy/aiosqlite 属后续 Phase 决策）。


def _build_async_engine() -> AsyncEngine | None:
    if not DATABASE_URL.startswith("postgresql+psycopg://"):
        return None
    return create_async_engine(DATABASE_URL, **engine_kwargs)


async_engine = _build_async_engine()
# expire_on_commit=False 是异步下的强制项：避免 commit 后属性访问触发隐式 IO
async_session_factory = async_sessionmaker(async_engine, expire_on_commit=False) if async_engine is not None else None


class Base(AsyncAttrs, DeclarativeBase):
    """SQLAlchemy 2.0 风格的声明式基类（AsyncAttrs 提供 awaitable_attrs 显式延迟加载逃生门）"""

    pass


from contextlib import asynccontextmanager, contextmanager


@contextmanager
def db_connection():
    """
    提供数据库连接的上下文管理器（用于手动管理事务）

    特点：
    - 不自动提交，需要手动调用 db.commit()
    - 异常时自动回滚
    - 保证连接关闭

    用法:
        with db_connection() as db:
            user = User(name="test")
            db.add(user)
            db.commit()  # 手动提交
    """
    db = SessionLocal()
    try:
        yield db
    except Exception as e:
        db.rollback()
        logging.error(f"[数据库] 事务执行失败，已回滚: {e}")
        raise
    finally:
        db.close()


@asynccontextmanager
async def async_db_connection() -> AsyncIterator[AsyncSession]:
    """``db_connection()`` 的异步孪生：自开短异步会话（不参与请求依赖注入）。

    用途：事件循环上的代码需要自开连接（不复用请求 Session）时——典型是 Canvas/Agent
    组件内部。同步版在 async 上下文里会阻塞事件循环；本函数是它的原位替换：

        async with async_db_connection() as db:
            await db.run_sync(lambda s: SomeService.get_by_id(s, pk))

    语义与同步版一致：不自动提交、异常回滚、退出关闭。
    """
    if async_session_factory is None:
        raise RuntimeError(f"异步引擎仅支持 PostgreSQL 后端，当前 DB_TYPE={DATABASE_TYPE} 无异步驱动（asyncmy/aiosqlite 接入见纯异步改造规范）")
    db = async_session_factory()
    try:
        yield db
    except Exception as e:
        await db.rollback()
        logging.error(f"[数据库] 异步事务执行失败，已回滚: {e}")
        raise
    finally:
        await db.close()


def get_db():
    """
    FastAPI 依赖注入：提供数据库会话

    特点：
    - 不自动提交，由 Service 层手动控制事务
    - 异常时自动回滚
    - 保证连接关闭
    - 配合 pool_pre_ping 和 tenacity 重试实现高可用

    用法:
        @router.post('/create')
        def create_user(
            request: CreateUserRequest,
            db: Session = Depends(get_db)
        ):
            # Service 层方法内部会调用 db.commit()
            user = UserService.save(db, **request.model_dump())
            return {"code": 0, "data": user}
    """
    db = SessionLocal()
    try:
        yield db
    except Exception as e:
        db.rollback()
        logging.debug(f"[数据库] 请求异常，事务已回滚: {type(e).__name__}")
        raise
    finally:
        db.close()


async def get_async_db() -> AsyncIterator[AsyncSession]:
    """
    FastAPI 依赖注入：提供异步数据库会话（与 get_db 并存至纯异步改造收口）

    - 事务边界由路由/service 显式控制（session.begin() 或显式 commit）
    - 异常时自动回滚；async with 保证会话关闭
    """
    if async_session_factory is None:
        raise RuntimeError(f"异步引擎仅支持 PostgreSQL 后端，当前 DB_TYPE={DATABASE_TYPE} 无异步驱动（asyncmy/aiosqlite 接入见纯异步改造规范）")
    async with async_session_factory() as session:
        try:
            yield session
        except Exception as e:
            await session.rollback()
            logging.debug(f"[数据库] 异步请求异常，事务已回滚: {type(e).__name__}")
            raise


# ==================== 连接池状态监控工具 ====================


def get_pool_status() -> dict:
    """
    获取数据库连接池的状态信息

    Returns:
        dict: 包含连接池状态的字典
            - pool_size: 连接池大小（配置的常驻连接数）
            - checked_out: 当前被取出使用的连接数
            - overflow: 溢出连接数（超出 pool_size 的连接）
            - checked_in: 池中可用的空闲连接数
            - total_connections: 总连接数
            - usage_rate: 连接池使用率（百分比）

    用法:
        # 在健康检查接口中使用
        @router.get('/health/db')
        def db_health():
            status = get_pool_status()
            if status['usage_rate'] > 80:
                return {"status": "warning", "data": status}
            return {"status": "healthy", "data": status}
    """
    pool = engine.pool

    pool_size = pool.size()
    checked_out = pool.checkedout()
    overflow = pool.overflow()
    checked_in = pool.checkedin()
    total = checked_out + checked_in

    # 计算使用率
    max_connections = pool_size + (pool._max_overflow if hasattr(pool, "_max_overflow") else 0)
    usage_rate = (checked_out / max_connections * 100) if max_connections > 0 else 0

    return {
        "pool_size": pool_size,  # 连接池大小
        "checked_out": checked_out,  # 已取出连接数
        "overflow": overflow,  # 溢出连接数
        "checked_in": checked_in,  # 池中空闲连接数
        "total_connections": total,  # 总连接数
        "usage_rate": round(usage_rate, 2),  # 使用率（%）
        "status": "warning" if usage_rate > 80 else "healthy",
    }


def check_db_connection() -> bool:
    """
    检查数据库连接是否正常

    Returns:
        bool: True 表示连接正常，False 表示连接异常

    用法:
        if not check_db_connection():
            logging.error("数据库连接异常！")
    """
    try:
        with db_connection() as db:
            db.execute(text("SELECT 1"))
        return True
    except Exception as e:
        logging.error(f"[数据库] 连接检查失败: {e}")
        return False


def close_stale_connections(age: int = 30):
    """
    关闭池中超过指定时间的空闲连接

    Args:
        age: 空闲时间阈值（秒）

    注意：
        SQLAlchemy 的 pool_recycle 参数已经自动处理过期连接
        这个函数主要用于手动触发清理

    用法:
        # 可以在定时任务中调用
        close_stale_connections(age=60)  # 关闭60秒以上的空闲连接
    """
    try:
        # 清理连接池中的过期连接
        engine.dispose()
        logging.info(f"[连接池] 已清理超过 {age} 秒的空闲连接")
    except Exception as e:
        logging.error(f"[连接池] 清理空闲连接失败: {e}")


# 保留原代码中的常量和辅助函数
CONTINUOUS_FIELD_TYPE = {int, float, datetime}
AUTO_DATE_TIMESTAMP_FIELD_PREFIX = {"create", "start", "end", "update", "read_access", "write_access"}


def is_continuous_field(cls: type[Any]) -> bool:
    """检查类型是否是连续字段类型（例如数值或日期类型）。"""
    if cls in CONTINUOUS_FIELD_TYPE:
        return True
    for p in cls.__bases__:
        if p in CONTINUOUS_FIELD_TYPE:
            return True
        elif p is not object:
            if is_continuous_field(p):
                return True
    return False


def auto_date_timestamp_field():
    """获取所有时间戳字段名称集合，如 {'create_time', 'update_time', ...}"""
    return {f"{f}_time" for f in AUTO_DATE_TIMESTAMP_FIELD_PREFIX}


def auto_date_timestamp_date_field():
    """获取所有日期字段名称集合，如 {'create_date', 'update_date', ...}"""
    return {f"{f}_date" for f in AUTO_DATE_TIMESTAMP_FIELD_PREFIX}


def timestamp_to_datetime(ts: int) -> datetime:
    """将毫秒时间戳转换为 UTC datetime 对象"""
    return datetime.fromtimestamp(ts / 1000, tz=UTC)


def get_utc_now():
    """获取当前UTC时间"""
    return datetime.now(UTC)


def get_timestamp_ms():
    """获取当前UTC时间的毫秒时间戳"""
    return int(get_utc_now().timestamp() * 1000)


# ==================== 批量更新数据规范化 ====================
# 类似 Peewee BaseModel._normalize_data 的功能
# 提供统一的数据规范化函数，供 CommonService 使用（SQLAlchemy 2.0 风格）


def normalize_update_data(model, values: dict) -> dict:
    """
    规范化批量更新的数据，自动注入时间戳字段。

    模拟 Peewee BaseModel._normalize_data 的行为：
    1. 自动设置 update_time 为当前时间戳
    2. 自动同步 *_time 和 *_date 字段（如果 *_time 被设置，自动设置对应的 *_date）

    参数:
        model: SQLAlchemy 模型类
        values: 更新值字典

    返回:
        规范化后的更新值字典（新字典，不修改原 values）

    使用示例（SQLAlchemy 2.0 风格）:
        from sqlalchemy import update

        values = normalize_update_data(Knowledgebase, {
            Knowledgebase.chunk_num: Knowledgebase.chunk_num + 10
        })
        stmt = update(Knowledgebase).where(Knowledgebase.id == kb_id).values(values)
        db.execute(stmt)
    """
    if not values:
        return values

    # 创建新字典，避免修改原 values
    result = dict(values)

    now = get_utc_now()
    now_ts = get_timestamp_ms()

    # 1. 自动设置 update_time（如果未显式设置）
    if hasattr(model, "update_time"):
        if "update_time" not in result and model.update_time not in result:
            result[model.update_time] = now_ts

    # 2. 自动同步 *_time 和 *_date 字段
    for prefix in AUTO_DATE_TIMESTAMP_FIELD_PREFIX:
        time_field = f"{prefix}_time"
        date_field = f"{prefix}_date"

        # 检查模型是否同时具有 *_time 和 *_date 字段
        if hasattr(model, time_field) and hasattr(model, date_field):
            time_attr = getattr(model, time_field)
            date_attr = getattr(model, date_field)

            # 获取 *_time 的值（可能以字符串或属性对象形式存在于 result 中）
            time_value = result.get(time_field) or result.get(time_attr)

            if time_value is not None:
                # 如果 *_date 未设置，自动从 *_time 同步
                if date_field not in result and date_attr not in result:
                    if isinstance(time_value, int):
                        result[date_attr] = timestamp_to_datetime(time_value)
                    elif isinstance(time_value, datetime):
                        result[date_attr] = time_value

    return result


class BaseModel(Base):
    __abstract__ = True

    id: Mapped[str] = mapped_column(String, primary_key=False, nullable=False, index=True, default=lambda: str(uuid.uuid4()))

    # 日期时间对象
    create_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True, default=get_utc_now)
    # 注意：不使用 onupdate，时间戳更新由 before_update 事件监听器控制
    # 这样可以只在有真正变更时才更新时间戳
    update_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True, default=get_utc_now)

    # 毫秒时间戳
    create_time: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True, default=get_timestamp_ms)
    # 注意：不使用 onupdate，时间戳更新由 before_update 事件监听器控制
    update_time: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True, default=get_timestamp_ms)

    def to_dict(self):
        return {c.name: getattr(self, c.name) for c in self.__table__.columns}

    @classmethod
    def query(cls, reverse=None, order_by=None, **kwargs):
        """SQLAlchemy 2.0 风格的查询方法"""
        session = SessionLocal()
        try:
            stmt = select(cls)
            filters = []
            for f_n, f_v in kwargs.items():
                attr_name = f"{f_n}"
                if not hasattr(cls, attr_name) or f_v is None:
                    continue
                column_attr = getattr(cls, attr_name)

                if isinstance(f_v, (list, set)):
                    f_v = list(f_v)
                    if is_continuous_field(type(column_attr)):
                        if len(f_v) == 2:
                            lt_value, gt_value = f_v
                            if lt_value is not None:
                                filters.append(column_attr >= lt_value)
                            if gt_value is not None:
                                filters.append(column_attr <= gt_value)
                    else:
                        filters.append(column_attr.in_(f_v))
                else:
                    filters.append(column_attr == f_v)

            if filters:
                stmt = stmt.where(*filters)

            if order_by:
                order_column = getattr(cls, order_by, None)
                if order_column is not None:
                    if reverse:
                        stmt = stmt.order_by(order_column.desc())
                    else:
                        stmt = stmt.order_by(order_column.asc())
                else:
                    stmt = stmt.order_by(cls.create_time.desc() if reverse else cls.create_time.asc())

            return session.scalars(stmt).all()
        finally:
            session.close()


# 使用SQLAlchemy事件来确保时间戳和日期时间的一致性
@event.listens_for(BaseModel, "before_insert", propagate=True)
def before_insert(mapper, connection, target):
    """在插入前同步时间字段"""
    now = get_utc_now()
    timestamp = int(now.timestamp() * 1000)

    target.create_date = now
    target.update_date = now
    target.create_time = timestamp
    target.update_time = timestamp


@event.listens_for(BaseModel, "before_update", propagate=True)
def before_update(mapper, connection, target):
    """在更新前同步更新时间字段

    关键改进：只有在对象真正有变更（除了时间字段外的其他字段）时才更新时间戳。
    这避免了以下问题：
    1. JSONB 字段被访问时可能导致对象被误判为 dirty
    2. 同一 session 中的批量操作导致所有加载的对象时间戳被同时更新

    注意：JSONB/JSON 字段使用深度比较来判断是否真正变更，因为 SQLAlchemy
    对可变类型的变更检测不可靠。
    """
    session = object_session(target)
    if session is None:
        return

    # 检查是否有真正的变更（排除时间戳字段本身）
    time_fields = {"update_time", "update_date", "create_time", "create_date"}
    has_real_changes = False

    # 获取 mapper 中定义的所有列属性
    for attr in mapper.column_attrs:
        attr_name = attr.key
        # 跳过时间戳字段
        if attr_name in time_fields:
            continue

        # 获取列类型
        column = attr.columns[0]
        column_type = type(column.type)

        # 对于 JSONB/JSON 字段，使用深度比较而不是 get_history
        # 因为 SQLAlchemy 对可变类型的变更检测不可靠
        if column_type in (JSONB, JSON):
            history = get_history(target, attr_name)
            if history.has_changes():
                # 进行深度比较：比较旧值和新值是否真的不同
                old_value = history.deleted[0] if history.deleted else None
                new_value = getattr(target, attr_name)
                # 只有当值真的不同时才认为是变更
                if old_value != new_value:
                    has_real_changes = True
                    break
        else:
            # 非 JSONB 字段，使用标准的 get_history
            history = get_history(target, attr_name)
            if history.has_changes():
                has_real_changes = True
                break

    # 只有在有真正变更时才更新时间戳
    if has_real_changes:
        now = get_utc_now()
        timestamp = int(now.timestamp() * 1000)
        target.update_date = now
        target.update_time = timestamp


class User(BaseModel):
    __tablename__ = "t_ai_users"
    __table_args__ = (
        sa.CheckConstraint(
            "account_kind IN ('local', 'external', 'hybrid')",
            name="ck_users_account_kind",
        ),
        sa.CheckConstraint(
            "account_kind <> 'external' OR password IS NULL",
            name="ck_users_external_password_null",
        ),
        sa.CheckConstraint(
            "account_kind = 'external' OR email IS NOT NULL",
            name="ck_users_password_account_email",
        ),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    access_token: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True)
    nickname: Mapped[str] = mapped_column(String(100), index=True, nullable=False)
    password: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True)
    email: Mapped[str | None] = mapped_column(String(255), unique=True, index=True, nullable=True)
    account_kind: Mapped[str] = mapped_column(
        String(16),
        index=True,
        nullable=False,
        default=UserAccountKind.LOCAL.value,
        server_default=text(f"'{UserAccountKind.LOCAL.value}'"),
    )
    avatar: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="avatar base64 string")
    language: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, default="English")
    color_schema: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, default="Bright")
    timezone: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True, default="UTC+8\tAsia/Shanghai")
    last_login_time: Mapped[datetime | None] = mapped_column(DateTime, index=True, nullable=True)
    is_authenticated: Mapped[bool] = mapped_column(Boolean, index=True, nullable=False, default=True)
    is_active: Mapped[bool] = mapped_column(Boolean, index=True, nullable=False, default=True)
    is_anonymous: Mapped[bool] = mapped_column(Boolean, index=True, nullable=False, default=False)
    login_channel: Mapped[str | None] = mapped_column(String, index=True, nullable=True, default=None)
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1")
    is_superuser: Mapped[bool | None] = mapped_column(Boolean, index=True, nullable=True, default=False)

    def to_dict(self, *, for_self: bool = False) -> dict[str, Any]:
        """Return a whitelist projection; only self responses include email."""

        result = {
            "id": self.id,
            "avatar": self.avatar,
            "account_kind": self.account_kind,
            "is_active": self.is_active,
            "is_anonymous": self.is_anonymous,
            "language": self.language,
            "nickname": self.nickname,
            "status": self.status,
            "timezone": self.timezone,
            "last_login_time": self.last_login_time,
            "is_superuser": self.is_superuser,
        }

        if for_self:
            result["email"] = self.email
        return result


class UserLoginIdentity(BaseModel):
    """A third-party sign-in identity bound to one platform account (EIM-ADR-29).

    The key is ``(provider, issuer, subject)``: for Feishu the issuer is the App ID
    and the subject is the app-scoped ``open_id``. An email never identifies anyone.
    This is the basic web-login tier; enterprise connections keep their own
    ``t_ai_external_identities`` rows.
    """

    __tablename__ = "t_ai_user_login_identities"
    __table_args__ = (
        sa.UniqueConstraint("provider", "issuer", "subject", name="uq_user_login_identities_provider_issuer_subject"),
        sa.UniqueConstraint("user_id", "provider", "issuer", name="uq_user_login_identities_user_provider_issuer"),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False, default=lambda: uuid.uuid4().hex)
    user_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey("usr_ai.t_ai_users.id", name="fk_user_login_identities_user_id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    issuer: Mapped[str] = mapped_column(String(128), nullable=False)
    subject: Mapped[str] = mapped_column(String(128), nullable=False)
    union_id: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    tenant_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class LoginRegistrationRequest(BaseModel):
    """A sign-up from a third-party identity waiting for an administrator (EIM-ADR-29).

    No platform account exists while a request is pending; approval creates the
    account and its ``UserLoginIdentity`` in one transaction.
    """

    __tablename__ = "t_ai_login_registration_requests"
    __table_args__ = (
        sa.UniqueConstraint("provider", "issuer", "subject", name="uq_login_registration_requests_provider_issuer_subject"),
        sa.CheckConstraint("state IN ('pending', 'approved', 'rejected')", name="ck_login_registration_requests_state"),
        sa.Index("ix_login_registration_requests_state_requested", "state", "requested_at"),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False, default=lambda: uuid.uuid4().hex)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    issuer: Mapped[str] = mapped_column(String(128), nullable=False)
    subject: Mapped[str] = mapped_column(String(128), nullable=False)
    union_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    tenant_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default=text("'pending'"))
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_by: Mapped[str | None] = mapped_column(
        String(32),
        sa.ForeignKey("usr_ai.t_ai_users.id", name="fk_login_registration_requests_decided_by", ondelete="SET NULL"),
        nullable=True,
    )
    user_id: Mapped[str | None] = mapped_column(
        String(32),
        sa.ForeignKey("usr_ai.t_ai_users.id", name="fk_login_registration_requests_user_id", ondelete="SET NULL"),
        nullable=True,
    )


class Tenant(BaseModel):
    __tablename__ = "t_ai_tenants"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    name: Mapped[str | None] = mapped_column(String(100), index=True, nullable=True, doc="Tenant name")
    public_key: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True)
    llm_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False, doc="default llm ID")
    tenant_llm_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="registered model ID")
    embd_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False, doc="default embedding model ID")
    tenant_embd_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="registered embedding model ID")
    asr_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False, doc="default ASR model ID")
    tenant_asr_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="default tenant ASR row id")
    img2txt_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False, doc="default image to text model ID")
    tenant_img2txt_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="default tenant image-to-text row id")
    rerank_id: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True, doc="default rerank model ID")
    tenant_rerank_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="default tenant rerank row id")
    tts_id: Mapped[str | None] = mapped_column(String(256), index=True, nullable=True, doc="default tts model ID")
    tenant_tts_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="default tenant tts row id")
    ocr_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    tenant_ocr_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    parser_ids: Mapped[str] = mapped_column(String(256), index=True, nullable=False, doc="document processors")
    credit: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=512)
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1", doc="is it validate(0: wasted，1: validate)")

    def to_dict(self):
        return {
            "tenant_id": self.id,
            "name": self.name,
            "llm_id": self.llm_id,
            "tenant_llm_id": self.tenant_llm_id,
            "embd_id": self.embd_id,
            "tenant_embd_id": self.tenant_embd_id,
            "rerank_id": self.rerank_id,
            "tenant_rerank_id": self.tenant_rerank_id,
            "asr_id": self.asr_id,
            "tenant_asr_id": self.tenant_asr_id,
            "img2txt_id": self.img2txt_id,
            "tenant_img2txt_id": self.tenant_img2txt_id,
            "tts_id": self.tts_id,
            "tenant_tts_id": self.tenant_tts_id,
            "ocr_id": self.ocr_id,
            "tenant_ocr_id": self.tenant_ocr_id,
            "parser_ids": self.parser_ids,
        }


class UserTenant(BaseModel):
    __tablename__ = "t_ai_user_tenants"
    __table_args__ = (
        sa.Index(
            "uq_user_tenants_active_tenant_user",
            "tenant_id",
            "user_id",
            unique=True,
            postgresql_where=text("status = '1'"),
        ),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True, index=False, nullable=False)
    user_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    role: Mapped[str] = mapped_column(String(128), index=True, nullable=False, doc="UserTenantRole")
    invited_by: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1")

    def to_dict(self):
        return {"tenant_id": self.tenant_id, "user_id": self.user_id, "role": self.role}


EXTERNAL_IDENTITY_ATTRIBUTE_KEYS = frozenset(
    {
        "display_name",
        "provider_status",
    }
)


class IdentityProviderTenant(BaseModel):
    """Verified ownership of one external enterprise by one platform tenant."""

    __tablename__ = "t_ai_identity_provider_tenants"
    __table_args__ = (
        sa.UniqueConstraint(
            "provider",
            "provider_tenant_key",
            name="uq_identity_provider_tenants_provider_tenant",
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "provider",
            "provider_tenant_key",
            name="uq_identity_provider_tenants_scope",
        ),
        sa.CheckConstraint(
            "btrim(provider) <> '' AND btrim(provider_tenant_key) <> ''",
            name="ck_identity_provider_tenants_nonempty",
        ),
        sa.Index(
            "ix_identity_provider_tenants_tenant_provider",
            "tenant_id",
            "provider",
        ),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        index=False,
        nullable=False,
        default=lambda: uuid.uuid4().hex,
    )
    tenant_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey(
            "usr_ai.t_ai_tenants.id",
            name="fk_identity_provider_tenants_tenant_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_tenant_key: Mapped[str] = mapped_column(String(255), nullable=False)
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        payload.pop("provider_tenant_key", None)
        return payload


class IdentityProviderAccount(BaseModel):
    """Server-owned installation boundary: one Provider Account, one tenant."""

    __tablename__ = "t_ai_identity_provider_accounts"
    __table_args__ = (
        sa.UniqueConstraint(
            "provider",
            "provider_tenant_key",
            "provider_account_key",
            name="uq_identity_provider_accounts_provider_account",
        ),
        sa.UniqueConstraint(
            "id",
            "tenant_id",
            "provider",
            name="uq_identity_provider_accounts_link_scope",
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "provider",
            "provider_tenant_key",
            "provider_account_key",
            name="uq_identity_provider_accounts_scope",
        ),
        sa.CheckConstraint(
            "btrim(provider) <> '' AND btrim(provider_tenant_key) <> '' AND btrim(provider_account_key) <> ''",
            name="ck_identity_provider_accounts_nonempty",
        ),
        sa.CheckConstraint(
            "identity_revision >= 1",
            name="ck_identity_provider_accounts_revision",
        ),
        sa.CheckConstraint(
            "identity_health_state IN ('pending', 'healthy', 'degraded', 'error', 'disabled')",
            name="ck_identity_provider_accounts_health_state",
        ),
        sa.CheckConstraint(
            "(identity_health_state = 'error' AND identity_health_error_code IS NOT NULL) OR (identity_health_state <> 'error' AND identity_health_error_code IS NULL)",
            name="ck_identity_provider_accounts_health_error",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "provider", "provider_tenant_key"],
            [
                "usr_ai.t_ai_identity_provider_tenants.tenant_id",
                "usr_ai.t_ai_identity_provider_tenants.provider",
                "usr_ai.t_ai_identity_provider_tenants.provider_tenant_key",
            ],
            name="fk_identity_provider_accounts_provider_tenant",
            ondelete="RESTRICT",
        ),
        sa.Index(
            "ix_identity_provider_accounts_tenant_health",
            "tenant_id",
            "identity_health_state",
        ),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        index=False,
        nullable=False,
        default=lambda: uuid.uuid4().hex,
    )
    tenant_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey(
            "usr_ai.t_ai_tenants.id",
            name="fk_identity_provider_accounts_tenant_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_tenant_key: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_account_key: Mapped[str] = mapped_column(String(255), nullable=False)
    identity_revision: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    last_scope_change_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_directory_event_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    identity_health_state: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=IdentityProviderHealthState.PENDING.value,
        server_default=text(f"'{IdentityProviderHealthState.PENDING.value}'"),
    )
    identity_health_error_code: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
    )
    # EIM-ADR-29: people of this organisation who sign in on the web with this
    # installation's app go through the enterprise connection, not the basic tier.
    # The database alone supplies the default, so inserts that do not set it
    # leave the column out and still work against revisions before it.
    web_login_enabled: Mapped[bool] = mapped_column(
        sa.Boolean,
        nullable=False,
        server_default=text("false"),
    )

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        payload.pop("provider_tenant_key", None)
        payload.pop("provider_account_key", None)
        payload.pop("identity_health_error_code", None)
        return payload


class IdentityTenantPolicy(BaseModel):
    """Authoritative, revisioned provisioning policy for one tenant."""

    __tablename__ = "t_ai_identity_tenant_policies"
    __table_args__ = (
        sa.UniqueConstraint(
            "tenant_id",
            name="uq_identity_tenant_policies_tenant",
        ),
        sa.CheckConstraint(
            "id = tenant_id",
            name="ck_identity_tenant_policies_identity",
        ),
        sa.CheckConstraint(
            "mode IN ('preprovisioned', 'link_only', 'jit')",
            name="ck_identity_tenant_policies_mode",
        ),
        sa.CheckConstraint(
            "revision >= 1",
            name="ck_identity_tenant_policies_revision",
        ),
        sa.CheckConstraint(
            "link_code_ttl_seconds BETWEEN 60 AND 900",
            name="ck_identity_tenant_policies_link_code_ttl",
        ),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        index=False,
        nullable=False,
    )
    tenant_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey(
            "usr_ai.t_ai_tenants.id",
            name="fk_identity_tenant_policies_tenant_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    revision: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    link_code_ttl_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )

    def to_dict(self) -> dict[str, Any]:
        """Return policy state without exposing its tenant identifier."""

        return {
            "mode": self.mode,
            "revision": self.revision,
            "link_code_ttl_seconds": self.link_code_ttl_seconds,
            "changed_at": self.changed_at,
        }


class IdentityProviderChannelLink(BaseModel):
    """Immutable one-to-one link from a Provider Account to a Channel."""

    __tablename__ = "t_ai_identity_provider_channel_links"
    __table_args__ = (
        sa.UniqueConstraint(
            "provider_account_id",
            name="uq_identity_provider_channel_links_account",
        ),
        sa.UniqueConstraint(
            "channel_id",
            name="uq_identity_provider_channel_links_channel",
        ),
        sa.CheckConstraint(
            "btrim(provider) <> ''",
            name="ck_identity_provider_channel_links_provider_nonempty",
        ),
        sa.ForeignKeyConstraint(
            ["provider_account_id", "tenant_id", "provider"],
            [
                "usr_ai.t_ai_identity_provider_accounts.id",
                "usr_ai.t_ai_identity_provider_accounts.tenant_id",
                "usr_ai.t_ai_identity_provider_accounts.provider",
            ],
            name="fk_identity_provider_channel_links_account_scope",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["channel_id", "tenant_id", "provider"],
            [
                "usr_ai.t_ai_chat_channels.id",
                "usr_ai.t_ai_chat_channels.tenant_id",
                "usr_ai.t_ai_chat_channels.channel",
            ],
            name="fk_identity_provider_channel_links_channel_scope",
            ondelete="RESTRICT",
        ),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        index=False,
        nullable=False,
        default=lambda: uuid.uuid4().hex,
    )
    tenant_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey(
            "usr_ai.t_ai_tenants.id",
            name="fk_identity_provider_channel_links_tenant_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_account_id: Mapped[str] = mapped_column(String(32), nullable=False)
    channel_id: Mapped[str] = mapped_column(String(32), nullable=False)
    linked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=get_utc_now,
    )

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        payload.pop("tenant_id", None)
        payload.pop("provider_account_id", None)
        payload.pop("channel_id", None)
        return payload


class ExternalIdentity(BaseModel):
    """Tenant-scoped link from a verified provider subject to ``User.id``."""

    __tablename__ = "t_ai_external_identities"
    __table_args__ = (
        sa.UniqueConstraint(
            "tenant_id",
            "provider",
            "provider_tenant_key",
            "subject_type",
            "subject_value",
            name="uq_external_identities_tenant_provider_subject",
        ),
        sa.UniqueConstraint(
            "id",
            "tenant_id",
            "provider",
            "provider_tenant_key",
            name="uq_external_identities_alias_parent",
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "user_id",
            "provider",
            "provider_tenant_key",
            "subject_type",
            name="uq_external_identities_tenant_user_provider_subject_type",
        ),
        sa.CheckConstraint(
            "btrim(provider) <> '' AND btrim(provider_tenant_key) <> '' AND btrim(subject_type) <> '' AND btrim(subject_value) <> ''",
            name="ck_external_identities_nonempty",
        ),
        sa.CheckConstraint(
            "state IN ('pending_link', 'active', 'inactive', 'revoked', 'conflict')",
            name="ck_external_identities_state",
        ),
        sa.CheckConstraint(
            "identity_revision >= 1",
            name="ck_external_identities_revision",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(attributes) = 'object'",
            name="ck_external_identities_attributes_object",
        ),
        sa.CheckConstraint(
            "attributes - ARRAY['display_name', 'provider_status']::text[] = '{}'::jsonb",
            name="ck_external_identities_attributes_keys",
        ),
        sa.CheckConstraint(
            "(NOT attributes ? 'display_name' OR attributes->'display_name' = 'null'::jsonb OR jsonb_typeof(attributes->'display_name') = 'string') "
            "AND (NOT attributes ? 'provider_status' OR attributes->'provider_status' = 'null'::jsonb OR jsonb_typeof(attributes->'provider_status') = 'string')",
            name="ck_external_identities_attributes_values",
        ),
        sa.CheckConstraint(
            "state <> 'active' OR verified_at IS NOT NULL",
            name="ck_external_identities_active_verified",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "provider", "provider_tenant_key"],
            [
                "usr_ai.t_ai_identity_provider_tenants.tenant_id",
                "usr_ai.t_ai_identity_provider_tenants.provider",
                "usr_ai.t_ai_identity_provider_tenants.provider_tenant_key",
            ],
            name="fk_external_identities_provider_tenant",
            ondelete="RESTRICT",
        ),
        sa.Index(
            "ix_external_identities_tenant_user_state",
            "tenant_id",
            "user_id",
            "state",
        ),
        sa.Index(
            "ix_external_identities_tenant_state_verified",
            "tenant_id",
            "state",
            "verified_at",
        ),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        index=False,
        nullable=False,
        default=lambda: uuid.uuid4().hex,
    )
    tenant_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey(
            "usr_ai.t_ai_tenants.id",
            name="fk_external_identities_tenant_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    user_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey(
            "usr_ai.t_ai_users.id",
            name="fk_external_identities_user_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_tenant_key: Mapped[str] = mapped_column(String(255), nullable=False)
    subject_type: Mapped[str] = mapped_column(String(64), nullable=False)
    subject_value: Mapped[str] = mapped_column(String(255), nullable=False)
    state: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=ExternalIdentityState.PENDING_LINK.value,
        server_default=text(f"'{ExternalIdentityState.PENDING_LINK.value}'"),
    )
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    identity_revision: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    attributes: Mapped[dict[str, str | None]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )

    @validates("attributes")
    def validate_attributes(
        self,
        _key: str,
        value: dict[str, str | None],
    ) -> dict[str, str | None]:
        """Reject unapproved provider payload fields before persistence."""

        if not isinstance(value, dict):
            raise ValueError("external identity attributes must be an object")
        unknown = set(value) - EXTERNAL_IDENTITY_ATTRIBUTE_KEYS
        if unknown:
            raise ValueError(f"unsupported external identity attributes: {sorted(unknown)}")
        invalid = sorted(key for key, item in value.items() if item is not None and not isinstance(item, str))
        if invalid:
            raise ValueError(f"external identity attributes must contain strings or null: {invalid}")
        return dict(value)

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        payload.pop("provider_tenant_key", None)
        payload.pop("subject_value", None)
        payload.pop("attributes", None)
        return payload


class ExternalIdentityAlias(BaseModel):
    """Tenant-scoped app/developer alias for a canonical external identity."""

    __tablename__ = "t_ai_external_identity_aliases"
    __table_args__ = (
        sa.UniqueConstraint(
            "tenant_id",
            "provider",
            "provider_tenant_key",
            "provider_account_key",
            "alias_type",
            "alias_value",
            name="uq_external_identity_aliases_tenant_provider_alias",
        ),
        sa.CheckConstraint(
            "alias_type IN ('open_id', 'union_id')",
            name="ck_external_identity_aliases_type",
        ),
        sa.CheckConstraint(
            "btrim(provider) <> '' AND btrim(provider_tenant_key) <> '' AND btrim(provider_account_key) <> '' AND btrim(alias_value) <> ''",
            name="ck_external_identity_aliases_nonempty",
        ),
        sa.ForeignKeyConstraint(
            [
                "external_identity_id",
                "tenant_id",
                "provider",
                "provider_tenant_key",
            ],
            [
                "usr_ai.t_ai_external_identities.id",
                "usr_ai.t_ai_external_identities.tenant_id",
                "usr_ai.t_ai_external_identities.provider",
                "usr_ai.t_ai_external_identities.provider_tenant_key",
            ],
            name="fk_external_identity_aliases_parent",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            [
                "tenant_id",
                "provider",
                "provider_tenant_key",
                "provider_account_key",
            ],
            [
                "usr_ai.t_ai_identity_provider_accounts.tenant_id",
                "usr_ai.t_ai_identity_provider_accounts.provider",
                "usr_ai.t_ai_identity_provider_accounts.provider_tenant_key",
                "usr_ai.t_ai_identity_provider_accounts.provider_account_key",
            ],
            name="fk_external_identity_aliases_provider_account",
            ondelete="RESTRICT",
        ),
        sa.Index(
            "ix_external_identity_aliases_tenant_identity",
            "tenant_id",
            "external_identity_id",
        ),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        index=False,
        nullable=False,
        default=lambda: uuid.uuid4().hex,
    )
    tenant_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey(
            "usr_ai.t_ai_tenants.id",
            name="fk_external_identity_aliases_tenant_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    external_identity_id: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_tenant_key: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_account_key: Mapped[str] = mapped_column(String(255), nullable=False)
    alias_type: Mapped[str] = mapped_column(String(32), nullable=False)
    alias_value: Mapped[str] = mapped_column(String(255), nullable=False)
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        payload.pop("provider_tenant_key", None)
        payload.pop("provider_account_key", None)
        payload.pop("alias_value", None)
        return payload


class IdentityLinkCode(BaseModel):
    """One-time, digest-only proof that an authenticated user requested a link."""

    __tablename__ = "t_ai_identity_link_codes"
    __table_args__ = (
        sa.UniqueConstraint(
            "digest_key_id",
            "code_digest",
            name="uq_identity_link_codes_digest",
        ),
        sa.UniqueConstraint(
            "id",
            "tenant_id",
            "provider",
            "provider_tenant_key",
            "provider_account_key",
            name="uq_identity_link_codes_event_scope",
        ),
        sa.CheckConstraint(
            "btrim(provider) <> '' AND btrim(provider_tenant_key) <> '' AND btrim(provider_account_key) <> '' AND btrim(target_user_id) <> '' AND btrim(digest_key_id) <> ''",
            name="ck_identity_link_codes_nonempty",
        ),
        sa.CheckConstraint(
            "code_digest ~ '^[0-9a-f]{64}$'",
            name="ck_identity_link_codes_hash",
        ),
        sa.CheckConstraint(
            "policy_revision >= 1",
            name="ck_identity_link_codes_revision",
        ),
        sa.CheckConstraint(
            "provider_account_revision >= 1",
            name="ck_identity_link_codes_account_revision",
        ),
        sa.CheckConstraint(
            "state IN ('pending', 'consumed', 'revoked')",
            name="ck_identity_link_codes_state",
        ),
        sa.CheckConstraint(
            "expires_at > issued_at AND expires_at <= issued_at + interval '15 minutes'",
            name="ck_identity_link_codes_lifetime",
        ),
        sa.CheckConstraint(
            "(state = 'pending' AND consumed_at IS NULL AND revoked_at IS NULL "
            "AND consumed_external_identity_id IS NULL) "
            "OR (state = 'consumed' AND consumed_at IS NOT NULL AND revoked_at IS NULL "
            "AND consumed_external_identity_id IS NOT NULL AND consumed_at >= issued_at "
            "AND consumed_at < expires_at) "
            "OR (state = 'revoked' AND consumed_at IS NULL AND revoked_at IS NOT NULL "
            "AND consumed_external_identity_id IS NULL AND revoked_at >= issued_at)",
            name="ck_identity_link_codes_state_fields",
        ),
        sa.ForeignKeyConstraint(
            [
                "tenant_id",
                "provider",
                "provider_tenant_key",
                "provider_account_key",
            ],
            [
                "usr_ai.t_ai_identity_provider_accounts.tenant_id",
                "usr_ai.t_ai_identity_provider_accounts.provider",
                "usr_ai.t_ai_identity_provider_accounts.provider_tenant_key",
                "usr_ai.t_ai_identity_provider_accounts.provider_account_key",
            ],
            name="fk_identity_link_codes_provider_account",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            [
                "consumed_external_identity_id",
                "tenant_id",
                "provider",
                "provider_tenant_key",
            ],
            [
                "usr_ai.t_ai_external_identities.id",
                "usr_ai.t_ai_external_identities.tenant_id",
                "usr_ai.t_ai_external_identities.provider",
                "usr_ai.t_ai_external_identities.provider_tenant_key",
            ],
            name="fk_identity_link_codes_consumed_identity",
            ondelete="RESTRICT",
        ),
        sa.Index(
            "ix_identity_link_codes_target_state_expiry",
            "target_user_id",
            "state",
            "expires_at",
        ),
        sa.Index(
            "ix_identity_link_codes_account_state_expiry",
            "tenant_id",
            "provider",
            "provider_tenant_key",
            "provider_account_key",
            "state",
            "expires_at",
        ),
        sa.Index(
            "uq_identity_link_codes_pending_target_account",
            "tenant_id",
            "provider",
            "provider_tenant_key",
            "provider_account_key",
            "target_user_id",
            unique=True,
            postgresql_where=text("state = 'pending'"),
        ),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        index=False,
        nullable=False,
        default=lambda: uuid.uuid4().hex,
    )
    tenant_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey(
            "usr_ai.t_ai_tenants.id",
            name="fk_identity_link_codes_tenant_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_tenant_key: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_account_key: Mapped[str] = mapped_column(String(255), nullable=False)
    target_user_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey(
            "usr_ai.t_ai_users.id",
            name="fk_identity_link_codes_target_user_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    digest_key_id: Mapped[str] = mapped_column(String(64), nullable=False)
    code_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    policy_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    provider_account_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    provider_account_last_scope_change_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    state: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
    )
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consumed_external_identity_id: Mapped[str | None] = mapped_column(
        String(32),
        nullable=True,
    )

    def to_dict(self) -> dict[str, Any]:
        """Return lifecycle metadata without identifiers or digest material."""

        return {
            "state": self.state,
            "policy_revision": self.policy_revision,
            "provider_account_revision": self.provider_account_revision,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "consumed_at": self.consumed_at,
            "revoked_at": self.revoked_at,
        }


class IdentityBindingEvent(BaseModel):
    """Append-only audit record for the first binding of one external identity."""

    __tablename__ = "t_ai_identity_binding_events"
    __table_args__ = (
        sa.UniqueConstraint(
            "external_identity_id",
            name="uq_identity_binding_events_identity",
        ),
        sa.UniqueConstraint(
            "link_code_id",
            name="uq_identity_binding_events_link_code",
        ),
        sa.UniqueConstraint(
            "request_digest_key_id",
            "request_digest",
            name="uq_identity_binding_events_request",
        ),
        sa.CheckConstraint(
            "btrim(provider) <> '' AND btrim(provider_tenant_key) <> '' "
            "AND btrim(provider_account_key) <> '' AND btrim(external_identity_id) <> '' "
            "AND btrim(target_user_id) <> '' AND btrim(request_digest_key_id) <> ''",
            name="ck_identity_binding_events_nonempty",
        ),
        sa.CheckConstraint(
            "request_digest ~ '^[0-9a-f]{64}$'",
            name="ck_identity_binding_events_hash",
        ),
        sa.CheckConstraint(
            "policy_revision >= 1",
            name="ck_identity_binding_events_revision",
        ),
        sa.CheckConstraint(
            "binding_method IN ('jit', 'preprovisioned', 'link_code', 'login_identity')",
            name="ck_identity_binding_events_method",
        ),
        sa.CheckConstraint(
            "(previous_account_kind IS NULL OR previous_account_kind IN ('local', 'external', 'hybrid')) AND result_account_kind IN ('external', 'hybrid')",
            name="ck_identity_binding_events_account_kind",
        ),
        sa.CheckConstraint(
            "(binding_method = 'jit' AND actor_user_id IS NULL AND link_code_id IS NULL "
            "AND previous_account_kind IS NULL AND result_account_kind = 'external') "
            "OR (binding_method = 'preprovisioned' AND actor_user_id IS NULL "
            "AND link_code_id IS NULL AND previous_account_kind IS NOT NULL "
            "AND ((previous_account_kind = 'local' AND result_account_kind = 'hybrid') "
            "OR (previous_account_kind = 'external' AND result_account_kind = 'external') "
            "OR (previous_account_kind = 'hybrid' AND result_account_kind = 'hybrid'))) "
            "OR (binding_method = 'link_code' AND actor_user_id = target_user_id "
            "AND link_code_id IS NOT NULL AND previous_account_kind IS NOT NULL "
            "AND ((previous_account_kind = 'local' AND result_account_kind = 'hybrid') "
            "OR (previous_account_kind = 'external' AND result_account_kind = 'external') "
            "OR (previous_account_kind = 'hybrid' AND result_account_kind = 'hybrid'))) "
            "OR (binding_method = 'login_identity' AND (actor_user_id IS NULL OR actor_user_id = target_user_id) "
            "AND link_code_id IS NULL AND previous_account_kind IS NOT NULL "
            "AND ((previous_account_kind = 'local' AND result_account_kind = 'hybrid') "
            "OR (previous_account_kind = 'external' AND result_account_kind = 'external') "
            "OR (previous_account_kind = 'hybrid' AND result_account_kind = 'hybrid')))",
            name="ck_identity_binding_events_method_shape",
        ),
        sa.CheckConstraint(
            "provider_verified_at <= occurred_at",
            name="ck_identity_binding_events_verified_time",
        ),
        sa.ForeignKeyConstraint(
            [
                "tenant_id",
                "provider",
                "provider_tenant_key",
                "provider_account_key",
            ],
            [
                "usr_ai.t_ai_identity_provider_accounts.tenant_id",
                "usr_ai.t_ai_identity_provider_accounts.provider",
                "usr_ai.t_ai_identity_provider_accounts.provider_tenant_key",
                "usr_ai.t_ai_identity_provider_accounts.provider_account_key",
            ],
            name="fk_identity_binding_events_provider_account",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            [
                "external_identity_id",
                "tenant_id",
                "provider",
                "provider_tenant_key",
            ],
            [
                "usr_ai.t_ai_external_identities.id",
                "usr_ai.t_ai_external_identities.tenant_id",
                "usr_ai.t_ai_external_identities.provider",
                "usr_ai.t_ai_external_identities.provider_tenant_key",
            ],
            name="fk_identity_binding_events_identity_scope",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            [
                "link_code_id",
                "tenant_id",
                "provider",
                "provider_tenant_key",
                "provider_account_key",
            ],
            [
                "usr_ai.t_ai_identity_link_codes.id",
                "usr_ai.t_ai_identity_link_codes.tenant_id",
                "usr_ai.t_ai_identity_link_codes.provider",
                "usr_ai.t_ai_identity_link_codes.provider_tenant_key",
                "usr_ai.t_ai_identity_link_codes.provider_account_key",
            ],
            name="fk_identity_binding_events_link_code_scope",
            ondelete="RESTRICT",
        ),
        sa.Index(
            "ix_identity_binding_events_tenant_target_time",
            "tenant_id",
            "target_user_id",
            "occurred_at",
        ),
        sa.Index(
            "ix_identity_binding_events_account_time",
            "tenant_id",
            "provider",
            "provider_tenant_key",
            "provider_account_key",
            "occurred_at",
        ),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        index=False,
        nullable=False,
        default=lambda: uuid.uuid4().hex,
    )
    tenant_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey(
            "usr_ai.t_ai_tenants.id",
            name="fk_identity_binding_events_tenant_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_tenant_key: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_account_key: Mapped[str] = mapped_column(String(255), nullable=False)
    external_identity_id: Mapped[str] = mapped_column(String(32), nullable=False)
    target_user_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey(
            "usr_ai.t_ai_users.id",
            name="fk_identity_binding_events_target_user_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    actor_user_id: Mapped[str | None] = mapped_column(
        String(32),
        sa.ForeignKey(
            "usr_ai.t_ai_users.id",
            name="fk_identity_binding_events_actor_user_id",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    link_code_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    binding_method: Mapped[str] = mapped_column(String(32), nullable=False)
    previous_account_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    result_account_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    policy_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    provider_verified_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    request_digest_key_id: Mapped[str] = mapped_column(String(64), nullable=False)
    request_digest: Mapped[str] = mapped_column(String(64), nullable=False)

    def to_dict(self) -> dict[str, Any]:
        """Return non-identifying audit metadata only."""

        return {
            "provider": self.provider,
            "binding_method": self.binding_method,
            "previous_account_kind": self.previous_account_kind,
            "result_account_kind": self.result_account_kind,
            "policy_revision": self.policy_revision,
            "provider_verified_at": self.provider_verified_at,
            "occurred_at": self.occurred_at,
        }


class EnterpriseSubjectLink(BaseModel):
    """Verified tenant-local business identity, separate from provider login."""

    __tablename__ = "t_ai_enterprise_subject_links"
    __table_args__ = (
        sa.UniqueConstraint(
            "tenant_id",
            "subject_type",
            "subject_value",
            name="uq_enterprise_subject_links_tenant_subject",
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "user_id",
            "subject_type",
            "issuer",
            "issuer_tenant",
            name="uq_enterprise_subject_links_resolver_slot",
        ),
        sa.CheckConstraint(
            "subject_type IN ('employee_no', 'talent_id', 'workcode')",
            name="ck_enterprise_subject_links_type",
        ),
        sa.CheckConstraint(
            "state IN ('active', 'inactive', 'conflict')",
            name="ck_enterprise_subject_links_state",
        ),
        sa.CheckConstraint(
            "state <> 'active' OR verified_at IS NOT NULL",
            name="ck_enterprise_subject_links_active_verified",
        ),
        sa.CheckConstraint(
            "btrim(subject_value) <> '' AND btrim(issuer) <> '' AND btrim(issuer_tenant) <> ''",
            name="ck_enterprise_subject_links_nonempty",
        ),
        sa.Index(
            "ix_enterprise_subject_links_tenant_user_type_state",
            "tenant_id",
            "user_id",
            "subject_type",
            "state",
        ),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        index=False,
        nullable=False,
        default=lambda: uuid.uuid4().hex,
    )
    tenant_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey(
            "usr_ai.t_ai_tenants.id",
            name="fk_enterprise_subject_links_tenant_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    user_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey(
            "usr_ai.t_ai_users.id",
            name="fk_enterprise_subject_links_user_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    subject_type: Mapped[str] = mapped_column(String(64), nullable=False)
    subject_value: Mapped[str] = mapped_column(String(255), nullable=False)
    issuer: Mapped[str] = mapped_column(String(128), nullable=False)
    issuer_tenant: Mapped[str] = mapped_column(String(255), nullable=False)
    state: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=EnterpriseSubjectState.INACTIVE.value,
        server_default=text(f"'{EnterpriseSubjectState.INACTIVE.value}'"),
    )
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    source_revision: Mapped[str | None] = mapped_column(String(255), nullable=True)

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        payload.pop("subject_value", None)
        payload.pop("issuer_tenant", None)
        return payload


class IdentityEventReceipt(BaseModel):
    """Minimal, body-free idempotency receipt for provider identity events."""

    __tablename__ = "t_ai_identity_event_receipts"
    __table_args__ = (
        sa.UniqueConstraint(
            "tenant_id",
            "provider",
            "provider_tenant_key",
            "provider_account_key",
            "event_type",
            "event_id",
            name="uq_identity_event_receipts_provider_event",
        ),
        sa.CheckConstraint(
            "processing_state IN ('processing', 'succeeded', 'failed')",
            name="ck_identity_event_receipts_state",
        ),
        sa.CheckConstraint(
            "event_hash ~ '^[0-9a-f]{64}$'",
            name="ck_identity_event_receipts_hash",
        ),
        sa.CheckConstraint(
            "(processing_state = 'processing' AND processed_at IS NULL AND error_code IS NULL) "
            "OR (processing_state = 'succeeded' AND processed_at IS NOT NULL AND error_code IS NULL) "
            "OR (processing_state = 'failed' AND processed_at IS NOT NULL AND error_code IS NOT NULL)",
            name="ck_identity_event_receipts_processed_at",
        ),
        sa.CheckConstraint(
            "btrim(provider) <> '' AND btrim(provider_tenant_key) <> '' AND btrim(provider_account_key) <> '' AND btrim(event_type) <> '' AND btrim(event_id) <> ''",
            name="ck_identity_event_receipts_nonempty",
        ),
        sa.ForeignKeyConstraint(
            [
                "external_identity_id",
                "tenant_id",
                "provider",
                "provider_tenant_key",
            ],
            [
                "usr_ai.t_ai_external_identities.id",
                "usr_ai.t_ai_external_identities.tenant_id",
                "usr_ai.t_ai_external_identities.provider",
                "usr_ai.t_ai_external_identities.provider_tenant_key",
            ],
            name="fk_identity_event_receipts_identity_scope",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            [
                "tenant_id",
                "provider",
                "provider_tenant_key",
                "provider_account_key",
            ],
            [
                "usr_ai.t_ai_identity_provider_accounts.tenant_id",
                "usr_ai.t_ai_identity_provider_accounts.provider",
                "usr_ai.t_ai_identity_provider_accounts.provider_tenant_key",
                "usr_ai.t_ai_identity_provider_accounts.provider_account_key",
            ],
            name="fk_identity_event_receipts_provider_account",
            ondelete="RESTRICT",
        ),
        sa.Index(
            "ix_identity_event_receipts_identity_id",
            "tenant_id",
            "external_identity_id",
        ),
        sa.Index(
            "ix_identity_event_receipts_tenant_state_created",
            "tenant_id",
            "processing_state",
            "create_date",
        ),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        index=False,
        nullable=False,
        default=lambda: uuid.uuid4().hex,
    )
    tenant_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey(
            "usr_ai.t_ai_tenants.id",
            name="fk_identity_event_receipts_tenant_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_tenant_key: Mapped[str] = mapped_column(String(255), nullable=False)
    provider_account_key: Mapped[str] = mapped_column(String(255), nullable=False)
    event_type: Mapped[str] = mapped_column(String(128), nullable=False)
    event_id: Mapped[str] = mapped_column(String(255), nullable=False)
    event_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    processing_state: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=IdentityEventReceiptState.PROCESSING.value,
        server_default=text(f"'{IdentityEventReceiptState.PROCESSING.value}'"),
    )
    event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    external_identity_id: Mapped[str | None] = mapped_column(
        String(32),
        nullable=True,
    )

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        payload.pop("provider_tenant_key", None)
        payload.pop("provider_account_key", None)
        payload.pop("event_id", None)
        payload.pop("event_hash", None)
        return payload


class IdentityReconciliationCheckpoint(BaseModel):
    """Durable per-account cursor, lease, and bounded-cycle counters."""

    __tablename__ = "t_ai_identity_reconciliation_checkpoints"
    __table_args__ = (
        sa.UniqueConstraint(
            "provider_account_id",
            name="uq_identity_reconciliation_checkpoints_account",
        ),
        sa.UniqueConstraint(
            "id",
            "provider_account_id",
            "tenant_id",
            "provider",
            name="uq_identity_reconciliation_checkpoints_target_scope",
        ),
        sa.CheckConstraint(
            "btrim(provider) <> ''",
            name="ck_identity_reconciliation_checkpoints_nonempty",
        ),
        sa.CheckConstraint(
            "lease_attempt >= 0 AND processed_count >= 0 AND tightened_count >= 0 AND error_count >= 0 AND consecutive_failures >= 0",
            name="ck_identity_reconciliation_checkpoints_counters",
        ),
        sa.CheckConstraint(
            "(lease_owner IS NULL AND lease_until IS NULL) OR (lease_owner IS NOT NULL AND btrim(lease_owner) <> '' AND lease_until IS NOT NULL)",
            name="ck_identity_reconciliation_checkpoints_lease",
        ),
        sa.CheckConstraint(
            "cycle_started_at IS NOT NULL OR cursor_identity_id IS NULL",
            name="ck_identity_reconciliation_checkpoints_cycle_cursor",
        ),
        sa.ForeignKeyConstraint(
            ["provider_account_id", "tenant_id", "provider"],
            [
                "usr_ai.t_ai_identity_provider_accounts.id",
                "usr_ai.t_ai_identity_provider_accounts.tenant_id",
                "usr_ai.t_ai_identity_provider_accounts.provider",
            ],
            name="fk_identity_reconciliation_checkpoints_account_scope",
            ondelete="RESTRICT",
        ),
        sa.Index(
            "ix_identity_reconciliation_checkpoints_due",
            "next_run_at",
            "lease_until",
        ),
        sa.Index(
            "ix_identity_reconciliation_checkpoints_tenant",
            "tenant_id",
            "provider",
        ),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        index=False,
        nullable=False,
        default=lambda: uuid.uuid4().hex,
    )
    provider_account_id: Mapped[str] = mapped_column(String(32), nullable=False)
    tenant_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey(
            "usr_ai.t_ai_tenants.id",
            name="fk_identity_reconciliation_checkpoints_tenant_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    cursor_identity_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    cycle_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    lease_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_attempt: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    processed_count: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    tightened_count: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    error_count: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    consecutive_failures: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    safe_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        payload.pop("provider_account_id", None)
        payload.pop("tenant_id", None)
        payload.pop("cursor_identity_id", None)
        payload.pop("lease_owner", None)
        payload.pop("safe_error_code", None)
        return payload


class IdentityReconciliationTarget(BaseModel):
    """Latest fenced observation state for one account/identity pair."""

    __tablename__ = "t_ai_identity_reconciliation_targets"
    __table_args__ = (
        sa.UniqueConstraint(
            "provider_account_id",
            "external_identity_id",
            name="uq_identity_reconciliation_targets_account_identity",
        ),
        sa.CheckConstraint(
            "state IN ('pending', 'completed', 'failed')",
            name="ck_identity_reconciliation_targets_state",
        ),
        sa.CheckConstraint(
            "last_outcome IS NULL OR last_outcome IN ('resolved', 'inactive', 'not_found', 'not_in_scope', 'unavailable', 'conflict', 'invalid')",
            name="ck_identity_reconciliation_targets_outcome",
        ),
        sa.CheckConstraint(
            "account_revision >= 1 AND identity_revision >= 1 AND not_found_count >= 0",
            name="ck_identity_reconciliation_targets_counters",
        ),
        sa.CheckConstraint(
            "(not_found_count = 0 AND first_not_found_at IS NULL AND last_not_found_at IS NULL) OR "
            "(not_found_count > 0 AND first_not_found_at IS NOT NULL AND last_not_found_at IS NOT NULL "
            "AND last_not_found_at >= first_not_found_at)",
            name="ck_identity_reconciliation_targets_not_found",
        ),
        sa.CheckConstraint(
            "(verified_at IS NULL AND proof_account_revision IS NULL AND proof_scope_change_at IS NULL "
            "AND proof_identity_revision IS NULL) OR "
            "(verified_at IS NOT NULL AND proof_account_revision >= 1 AND proof_identity_revision >= 1)",
            name="ck_identity_reconciliation_targets_proof_fence",
        ),
        sa.CheckConstraint(
            "btrim(provider) <> '' AND btrim(provider_tenant_key) <> ''",
            name="ck_identity_reconciliation_targets_nonempty",
        ),
        sa.ForeignKeyConstraint(
            ["checkpoint_id", "provider_account_id", "tenant_id", "provider"],
            [
                "usr_ai.t_ai_identity_reconciliation_checkpoints.id",
                "usr_ai.t_ai_identity_reconciliation_checkpoints.provider_account_id",
                "usr_ai.t_ai_identity_reconciliation_checkpoints.tenant_id",
                "usr_ai.t_ai_identity_reconciliation_checkpoints.provider",
            ],
            name="fk_identity_reconciliation_targets_checkpoint_scope",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["provider_account_id", "tenant_id", "provider"],
            [
                "usr_ai.t_ai_identity_provider_accounts.id",
                "usr_ai.t_ai_identity_provider_accounts.tenant_id",
                "usr_ai.t_ai_identity_provider_accounts.provider",
            ],
            name="fk_identity_reconciliation_targets_account_scope",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            [
                "external_identity_id",
                "tenant_id",
                "provider",
                "provider_tenant_key",
            ],
            [
                "usr_ai.t_ai_external_identities.id",
                "usr_ai.t_ai_external_identities.tenant_id",
                "usr_ai.t_ai_external_identities.provider",
                "usr_ai.t_ai_external_identities.provider_tenant_key",
            ],
            name="fk_identity_reconciliation_targets_identity_scope",
            ondelete="RESTRICT",
        ),
        sa.Index(
            "ix_identity_reconciliation_targets_pending",
            "checkpoint_id",
            "state",
            "next_attempt_at",
        ),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        index=False,
        nullable=False,
        default=lambda: uuid.uuid4().hex,
    )
    checkpoint_id: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_account_id: Mapped[str] = mapped_column(String(32), nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_tenant_key: Mapped[str] = mapped_column(String(255), nullable=False)
    external_identity_id: Mapped[str] = mapped_column(String(32), nullable=False)
    account_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    account_scope_change_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    identity_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
    )
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_outcome: Mapped[str | None] = mapped_column(String(16), nullable=True)
    not_found_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    first_not_found_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_not_found_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    proof_account_revision: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    proof_scope_change_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    proof_identity_revision: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    safe_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        payload.pop("checkpoint_id", None)
        payload.pop("provider_account_id", None)
        payload.pop("tenant_id", None)
        payload.pop("provider_tenant_key", None)
        payload.pop("external_identity_id", None)
        payload.pop("safe_error_code", None)
        return payload


class McpInteraction(BaseModel):
    """Provider-neutral durable MCP input round owned by MultiRAG Host."""

    __tablename__ = "t_ai_mcp_interactions"
    __table_args__ = (
        sa.UniqueConstraint(
            "id",
            "tenant_id",
            name="uq_mcp_interactions_id_tenant",
        ),
        sa.CheckConstraint(
            "state IN ('awaiting_input', 'response_ready', 'resuming', 'completed', 'declined', 'cancelled', 'expired', 'failed')",
            name="ck_mcp_interactions_state",
        ),
        sa.CheckConstraint(
            "effect IN ('read', 'prepare', 'side_effect')",
            name="ck_mcp_interactions_effect",
        ),
        sa.CheckConstraint(
            "replay_mode IN ('reusable', 'single_use')",
            name="ck_mcp_interactions_replay_mode",
        ),
        sa.CheckConstraint(
            "revision > 0 AND round_count > 0 AND credential_generation >= 0",
            name="ck_mcp_interactions_revision_round",
        ),
        sa.CheckConstraint(
            "call_digest ~ '^[0-9a-f]{64}$' AND schema_digest ~ '^[0-9a-f]{64}$' AND (output_schema_digest IS NULL OR output_schema_digest ~ '^[0-9a-f]{64}$')",
            name="ck_mcp_interactions_digest",
        ),
        sa.CheckConstraint(
            "(output_schema_digest IS NULL AND output_schema_ciphertext IS NULL AND output_schema_key_id IS NULL) OR "
            "(output_schema_digest IS NOT NULL AND output_schema_ciphertext IS NOT NULL AND output_schema_key_id IS NOT NULL)",
            name="ck_mcp_interactions_output_schema_payload",
        ),
        sa.CheckConstraint(
            "btrim(agent_id) <> '' AND btrim(agent_revision_id) <> '' AND btrim(mcp_server_id) <> '' AND btrim(resource_name) <> '' AND btrim(resource_uri) <> '' AND btrim(tool_name) <> ''",
            name="ck_mcp_interactions_binding_nonempty",
        ),
        sa.Index(
            "ix_mcp_interactions_tenant_user_state",
            "tenant_id",
            "platform_user_id",
            "state",
        ),
        sa.Index(
            "ix_mcp_interactions_state_expiry",
            "state",
            "expires_at",
        ),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        index=False,
        nullable=False,
        default=lambda: uuid.uuid4().hex,
    )
    tenant_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey(
            "usr_ai.t_ai_tenants.id",
            name="fk_mcp_interactions_tenant_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    platform_user_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey(
            "usr_ai.t_ai_users.id",
            name="fk_mcp_interactions_platform_user_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    external_identity_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    identity_revision: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    agent_id: Mapped[str] = mapped_column(String(255), nullable=False)
    agent_revision_id: Mapped[str] = mapped_column(String(255), nullable=False)
    mcp_server_id: Mapped[str] = mapped_column(String(32), nullable=False)
    resource_name: Mapped[str] = mapped_column(String(128), nullable=False)
    resource_uri: Mapped[str] = mapped_column(Text, nullable=False)
    tool_name: Mapped[str] = mapped_column(String(255), nullable=False)
    call_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    schema_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    output_schema_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    output_schema_ciphertext: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_schema_key_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    original_arguments_ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    original_arguments_key_id: Mapped[str] = mapped_column(String(16), nullable=False)
    input_requests_ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    input_requests_key_id: Mapped[str] = mapped_column(String(16), nullable=False)
    request_state_ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    request_state_key_id: Mapped[str] = mapped_column(String(16), nullable=False)
    policy_revision: Mapped[str] = mapped_column(String(128), nullable=False)
    credential_generation: Mapped[int] = mapped_column(BigInteger, nullable=False)
    effect: Mapped[str] = mapped_column(String(16), nullable=False)
    replay_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    round_count: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    result_ciphertext: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_key_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    presentation_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=get_utc_now,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=get_utc_now,
    )


class McpInteractionResumeJob(BaseModel):
    """One durable, idempotent user response and bounded recovery lease."""

    __tablename__ = "t_ai_mcp_interaction_resume_jobs"
    __table_args__ = (
        sa.UniqueConstraint(
            "interaction_id",
            "revision",
            name="uq_mcp_interaction_jobs_round",
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "response_idempotency_key",
            name="uq_mcp_interaction_jobs_tenant_idempotency",
        ),
        sa.ForeignKeyConstraint(
            ["interaction_id", "tenant_id"],
            [
                "usr_ai.t_ai_mcp_interactions.id",
                "usr_ai.t_ai_mcp_interactions.tenant_id",
            ],
            name="fk_mcp_interaction_jobs_interaction_scope",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "state IN ('response_ready', 'leased', 'succeeded', 'terminal_failed')",
            name="ck_mcp_interaction_jobs_state",
        ),
        sa.CheckConstraint(
            "revision > 0 AND attempt >= 0",
            name="ck_mcp_interaction_jobs_revision_attempt",
        ),
        sa.CheckConstraint(
            "(state = 'leased' AND lease_owner IS NOT NULL AND lease_until IS NOT NULL) OR (state <> 'leased' AND lease_owner IS NULL AND lease_until IS NULL)",
            name="ck_mcp_interaction_jobs_lease",
        ),
        sa.CheckConstraint(
            "response_idempotency_key ~ '^[0-9a-f]{64}$'",
            name="ck_mcp_interaction_jobs_idempotency",
        ),
        sa.Index(
            "ix_mcp_interaction_jobs_ready",
            "state",
            "next_attempt_at",
            "created_at",
        ),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        index=False,
        nullable=False,
        default=lambda: uuid.uuid4().hex,
    )
    interaction_id: Mapped[str] = mapped_column(String(32), nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    response_idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    input_response_ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    input_response_key_id: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    lease_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    safe_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=get_utc_now,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=get_utc_now,
    )


class McpInteractionPresentation(BaseModel):
    """Revision-bound Channel presentation, callback inbox, and delivery lease."""

    __tablename__ = "t_ai_mcp_interaction_presentations"
    __table_args__ = (
        sa.UniqueConstraint(
            "interaction_id",
            "revision",
            name="uq_mcp_interaction_presentations_round",
        ),
        sa.UniqueConstraint(
            "binding_id",
            "source_event_digest",
            name="uq_mcp_interaction_presentations_source_event",
        ),
        sa.UniqueConstraint(
            "id",
            "binding_id",
            name="uq_mcp_interaction_presentations_id_binding",
        ),
        sa.ForeignKeyConstraint(
            ["interaction_id", "tenant_id"],
            [
                "usr_ai.t_ai_mcp_interactions.id",
                "usr_ai.t_ai_mcp_interactions.tenant_id",
            ],
            name="fk_mcp_interaction_presentations_interaction_scope",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["binding_id"],
            ["usr_ai.t_ai_channel_bindings.id"],
            name="fk_mcp_interaction_presentations_binding_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["provider_account_id", "tenant_id", "provider"],
            [
                "usr_ai.t_ai_identity_provider_accounts.id",
                "usr_ai.t_ai_identity_provider_accounts.tenant_id",
                "usr_ai.t_ai_identity_provider_accounts.provider",
            ],
            name="fk_mcp_interaction_presentations_provider_account_scope",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "response_state IN ('open', 'received', 'claimed', 'terminal')",
            name="ck_mcp_interaction_presentations_response_state",
        ),
        sa.CheckConstraint(
            "delivery_kind IN ('form', 'terminal')",
            name="ck_mcp_interaction_presentations_delivery_kind",
        ),
        sa.CheckConstraint(
            "delivery_state IN ('pending', 'leased', 'delivered', 'failed')",
            name="ck_mcp_interaction_presentations_delivery_state",
        ),
        sa.CheckConstraint(
            "revision > 0 AND binding_generation > 0 AND delivery_attempt >= 0",
            name="ck_mcp_interaction_presentations_counters",
        ),
        sa.CheckConstraint(
            "btrim(provider) <> '' AND btrim(conversation_ref) <> '' AND btrim(presentation_ref) <> ''",
            name="ck_mcp_interaction_presentations_nonempty",
        ),
        sa.CheckConstraint(
            "source_event_digest ~ '^[0-9a-f]{64}$'",
            name="ck_mcp_interaction_presentations_source_digest",
        ),
        sa.CheckConstraint(
            "nonce_digest IS NULL OR nonce_digest ~ '^[0-9a-f]{64}$'",
            name="ck_mcp_interaction_presentations_nonce_digest",
        ),
        sa.CheckConstraint(
            "delivery_token_digest IS NULL OR delivery_token_digest ~ '^[0-9a-f]{64}$'",
            name="ck_mcp_interaction_presentations_delivery_token_digest",
        ),
        sa.CheckConstraint(
            "(form_mapping_ciphertext IS NULL AND form_mapping_key_id IS NULL) OR (form_mapping_ciphertext IS NOT NULL AND form_mapping_key_id IS NOT NULL)",
            name="ck_mcp_interaction_presentations_form_mapping",
        ),
        sa.CheckConstraint(
            "(delivery_state = 'leased' AND delivery_lease_owner IS NOT NULL AND delivery_lease_until IS NOT NULL "
            "AND delivery_token_digest IS NOT NULL) OR "
            "(delivery_state <> 'leased' AND delivery_lease_owner IS NULL AND delivery_lease_until IS NULL "
            "AND delivery_token_digest IS NULL)",
            name="ck_mcp_interaction_presentations_delivery_lease",
        ),
        sa.Index(
            "ix_mcp_interaction_presentations_delivery_ready",
            "binding_id",
            "binding_generation",
            "delivery_state",
            "delivery_next_attempt_at",
            "delivery_lease_until",
            "created_at",
        ),
        sa.Index(
            "ix_mcp_interaction_presentations_reconcile",
            "response_state",
            "updated_at",
        ),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        index=False,
        nullable=False,
        default=lambda: uuid.uuid4().hex,
    )
    interaction_id: Mapped[str] = mapped_column(String(32), nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    binding_id: Mapped[str] = mapped_column(String(32), nullable=False)
    binding_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_account_id: Mapped[str] = mapped_column(String(32), nullable=False)
    source_event_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    conversation_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    presentation_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    response_state: Mapped[str] = mapped_column(String(16), nullable=False, default="open")

    delivery_kind: Mapped[str] = mapped_column(String(16), nullable=False, default="form")
    delivery_state: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    delivery_projection: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    form_mapping_ciphertext: Mapped[str | None] = mapped_column(Text, nullable=True)
    form_mapping_key_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    nonce_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    delivery_token_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    delivery_lease_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    delivery_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivery_attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    delivery_next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    safe_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=get_utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=get_utc_now)


class McpInteractionCallbackReceipt(BaseModel):
    """One durable, replay-safe Feishu form callback awaiting Principal resolution."""

    __tablename__ = "t_ai_mcp_interaction_callback_receipts"
    __table_args__ = (
        sa.UniqueConstraint(
            "binding_id",
            "event_digest",
            name="uq_mcp_interaction_callback_receipts_event",
        ),
        sa.ForeignKeyConstraint(
            ["presentation_id", "binding_id"],
            [
                "usr_ai.t_ai_mcp_interaction_presentations.id",
                "usr_ai.t_ai_mcp_interaction_presentations.binding_id",
            ],
            name="fk_mcp_interaction_callback_receipts_presentation_scope",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["binding_id"],
            ["usr_ai.t_ai_channel_bindings.id"],
            name="fk_mcp_interaction_callback_receipts_binding_id",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "state IN ('received', 'leased', 'claimed', 'rejected')",
            name="ck_mcp_interaction_callback_receipts_state",
        ),
        sa.CheckConstraint(
            "attempt >= 0 AND event_digest ~ '^[0-9a-f]{64}$' AND payload_digest ~ '^[0-9a-f]{64}$'",
            name="ck_mcp_interaction_callback_receipts_attempt_digest",
        ),
        sa.CheckConstraint(
            "(state = 'leased' AND lease_owner IS NOT NULL AND lease_until IS NOT NULL) OR (state <> 'leased' AND lease_owner IS NULL AND lease_until IS NULL)",
            name="ck_mcp_interaction_callback_receipts_lease",
        ),
        sa.Index(
            "ix_mcp_interaction_callback_receipts_ready",
            "state",
            "next_attempt_at",
            "lease_until",
            "created_at",
        ),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(
        String(32),
        primary_key=True,
        index=False,
        nullable=False,
        default=lambda: uuid.uuid4().hex,
    )
    presentation_id: Mapped[str] = mapped_column(String(32), nullable=False)
    binding_id: Mapped[str] = mapped_column(String(32), nullable=False)
    event_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    payload_key_id: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="received")
    lease_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    safe_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=get_utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=get_utc_now)


class LLMFactories(BaseModel):
    __tablename__ = "t_ai_llm_factories"
    __table_args__ = {"schema": "usr_ai"}

    name: Mapped[str] = mapped_column(String(128), primary_key=True, index=False, nullable=False, doc="LLM factory name")
    logo: Mapped[str | None] = mapped_column(Text, index=False, nullable=True)
    tags: Mapped[str] = mapped_column(String(255), index=True, nullable=False, doc="LLM, Text Embedding, Image2Text, ASR")
    rank: Mapped[int | None] = mapped_column(Integer, index=False, default=0)
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1", doc="is it validate(0: wasted，1: validate)")


class LLM(BaseModel):
    __tablename__ = "t_ai_llms"
    __table_args__ = {"schema": "usr_ai"}

    fid: Mapped[str] = mapped_column(String(128), primary_key=True, index=True, nullable=False, doc="LLM factory id")
    llm_name: Mapped[str] = mapped_column(String(128), primary_key=True, index=True, nullable=False)
    mdl_type: Mapped[str] = mapped_column(String(128), index=True, nullable=False, doc="LLM, Text Embedding, Image2Text, ASR")
    max_tokens: Mapped[int] = mapped_column(BigInteger, index=False, nullable=False, default=0)
    tags: Mapped[str] = mapped_column(String(255), index=True, nullable=False, doc="LLM, Text Embedding, Image2Text, Chat, 32k...")
    is_tools: Mapped[bool] = mapped_column(Boolean, index=True, nullable=False, default=False, doc="support tools")
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1", doc="is it validate(0: wasted，1: validate)")


class TenantModelProvider(BaseModel):
    __tablename__ = "t_ai_tenant_model_providers"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "provider_name", name="uq_model_provider_owner_name"),
        sa.CheckConstraint("status IN ('active', 'inactive')", name="ck_model_provider_status"),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    provider_name: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(8), nullable=False, default="active", server_default="active")


class TenantModelInstance(BaseModel):
    __tablename__ = "t_ai_tenant_model_instances"
    __table_args__ = (
        sa.UniqueConstraint("provider_id", "instance_name", name="uq_model_instance_provider_name"),
        sa.CheckConstraint("status IN ('active', 'inactive')", name="ck_model_instance_status"),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    provider_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_tenant_model_providers.id", ondelete="RESTRICT"), nullable=False, index=True)
    instance_name: Mapped[str] = mapped_column(String(128), nullable=False)
    api_key: Mapped[str] = mapped_column(Text, nullable=False)
    base_url: Mapped[str] = mapped_column(String(2048), nullable=False, default="", server_default="")
    region: Mapped[str] = mapped_column(String(128), nullable=False, default="", server_default="")
    status: Mapped[str] = mapped_column(String(8), nullable=False, default="active", server_default="active")


class ImageBatch(Base):
    """One private generation and its ordered outputs. No provider response or credentials."""

    __tablename__ = "t_ai_image_batches"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "owner_id", "request_id", name="uq_image_batch_request"),
        sa.Index("ix_image_batch_gallery", "tenant_id", "owner_id", "created_at", "id"),
        sa.Index("ix_image_batch_session", "session_id"),
        sa.Index("ix_image_batch_poll", "next_poll_at", postgresql_where=sa.text("next_poll_at IS NOT NULL")),
        sa.CheckConstraint("state IN ('queued','running','succeeded','failed','unknown','removed')", name="ck_image_batch_state"),
        {"schema": "usr_ai"},
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(32))
    owner_id: Mapped[str] = mapped_column(String(32))
    request_id: Mapped[str] = mapped_column(String(96))
    fingerprint: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(16))
    saved: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa.false())
    error_code: Mapped[str | None] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(16))
    chat_id: Mapped[str | None] = mapped_column(String(32))
    session_id: Mapped[str | None] = mapped_column(String(32))
    model_id: Mapped[str] = mapped_column(String(32))
    model_name: Mapped[str] = mapped_column(String(255))
    provider: Mapped[str] = mapped_column(String(128))
    prompt: Mapped[str] = mapped_column(Text)
    params: Mapped[dict[str, Any]] = mapped_column(JSONB)
    input_ids: Mapped[list[str]] = mapped_column(JSONB)
    mask_file_id: Mapped[str | None] = mapped_column(String(32))
    images: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    upstream_id: Mapped[str | None] = mapped_column(String(192))
    next_poll_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class _StudioRecord:
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: uuid.uuid4().hex)
    tenant_id: Mapped[str] = mapped_column(String(32))
    owner_id: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    request_id: Mapped[str] = mapped_column(String(96))
    fingerprint: Mapped[str] = mapped_column(String(64))


class StudioMission(_StudioRecord, Base):
    """One project proposal or one approved set of trials. A proposal never grants execution."""

    __tablename__ = "t_ai_studio_mission"
    __table_args__ = (
        sa.UniqueConstraint("project_id", "request_id", name="uq_studio_mission_request"),
        sa.CheckConstraint("kind IN ('plan','batch') AND epoch >= 0", name="ck_studio_mission_kind"),
        sa.CheckConstraint(
            "state IN ('queued','running','sending','ready','pausing','paused','stopping','stopped','failed','uncertain','complete','partial')",
            name="ck_studio_mission_state",
        ),
        sa.Index("ix_studio_mission_recent", "project_id", "created_at", "id"),
        sa.Index("ix_studio_mission_live", "tenant_id", "state", "due_at", postgresql_where=sa.text("state IN ('queued','running','sending','pausing','stopping')")),
        {"schema": "usr_ai"},
    )
    project_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_studio_project.id"))
    revision_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_studio_revision.id"))
    parent_id: Mapped[str | None] = mapped_column(String(32))
    model_id: Mapped[str | None] = mapped_column(String(32))
    kind: Mapped[str] = mapped_column(String(12))
    state: Mapped[str] = mapped_column(String(16))
    epoch: Mapped[int] = mapped_column(Integer)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lease: Mapped[str | None] = mapped_column(String(32))
    scope: Mapped[dict[str, Any]] = mapped_column(JSONB)
    receipt: Mapped[dict[str, Any]] = mapped_column(JSONB)


class StudioSkill(_StudioRecord, Base):
    """Immutable skill editions. Visibility is determined by the newest edition only."""

    __tablename__ = "t_ai_studio_skill"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "owner_id", "request_id", name="uq_studio_skill_request"),
        sa.UniqueConstraint("series_id", "number", name="uq_studio_skill_edition"),
        sa.CheckConstraint("number > 0", name="ck_studio_skill_number"),
        sa.CheckConstraint("visibility IN ('private','team','retired')", name="ck_studio_skill_visibility"),
        sa.Index("ix_studio_skill_recent", "tenant_id", "created_at", "id"),
        {"schema": "usr_ai"},
    )
    series_id: Mapped[str] = mapped_column(String(32))
    number: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(80))
    visibility: Mapped[str] = mapped_column(String(12))
    recipe: Mapped[dict[str, Any]] = mapped_column(JSONB)
    binding: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class StudioProject(_StudioRecord, Base):
    __tablename__ = "t_ai_studio_project"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "owner_id", "request_id", name="uq_studio_project_request"),
        sa.Index("ix_studio_project_recent", "tenant_id", "owner_id", "updated_at", "id"),
        {"schema": "usr_ai"},
    )
    title: Mapped[str] = mapped_column(String(140))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class StudioBranch(_StudioRecord, Base):
    __tablename__ = "t_ai_studio_branch"
    __table_args__ = (
        sa.UniqueConstraint("project_id", "request_id", name="uq_studio_branch_request"),
        sa.UniqueConstraint("project_id", "title", name="uq_studio_branch_title"),
        sa.CheckConstraint("head > 0", name="ck_studio_branch_head"),
        {"schema": "usr_ai"},
    )
    project_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_studio_project.id"))
    title: Mapped[str] = mapped_column(String(80))
    head: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class StudioRevision(_StudioRecord, Base):
    """Immutable cut. A branch starts with a new revision pointing to the fork point."""

    __tablename__ = "t_ai_studio_revision"
    __table_args__ = (
        sa.UniqueConstraint("branch_id", "request_id", name="uq_studio_revision_request"),
        sa.UniqueConstraint("branch_id", "number", name="uq_studio_revision_number"),
        sa.CheckConstraint("number > 0", name="ck_studio_revision_number"),
        {"schema": "usr_ai"},
    )
    branch_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_studio_branch.id"))
    parent_id: Mapped[str | None] = mapped_column(sa.ForeignKey("usr_ai.t_ai_studio_revision.id"))
    number: Mapped[int] = mapped_column(Integer)
    label: Mapped[str] = mapped_column(String(120))
    document: Mapped[dict[str, Any]] = mapped_column(JSONB)
    impact: Mapped[dict[str, Any]] = mapped_column(JSONB)


class StudioAsset(_StudioRecord, Base):
    """Immutable original with optional proxy, poster and layered recipe."""

    __tablename__ = "t_ai_studio_asset"
    __table_args__ = (
        sa.UniqueConstraint("project_id", "request_id", name="uq_studio_asset_request"),
        sa.Index("ix_studio_asset_recent", "project_id", "created_at"),
        sa.CheckConstraint("kind IN ('image','video','audio') AND size > 0", name="ck_studio_asset_kind"),
        {"schema": "usr_ai"},
    )
    project_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_studio_project.id"))
    kind: Mapped[str] = mapped_column(String(12))
    name: Mapped[str] = mapped_column(String(160))
    size: Mapped[int] = mapped_column(BigInteger)
    digest: Mapped[str] = mapped_column(String(64))
    properties: Mapped[dict[str, Any]] = mapped_column(JSONB)
    files: Mapped[dict[str, Any]] = mapped_column(JSONB)
    origin: Mapped[dict[str, Any]] = mapped_column(JSONB)


class StudioJob(_StudioRecord, Base):
    __tablename__ = "t_ai_studio_job"
    __table_args__ = (
        sa.UniqueConstraint("project_id", "request_id", name="uq_studio_job_request"),
        sa.Index("ix_studio_job_recent", "project_id", "created_at"),
        sa.Index("ix_studio_job_due", "state", "due_at", postgresql_where=sa.text("state IN ('queued','running')")),
        sa.CheckConstraint("kind IN ('plan','review','package') AND state IN ('queued','running','complete','failed','interrupted','cancelled')", name="ck_studio_job_state"),
        {"schema": "usr_ai"},
    )
    project_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_studio_project.id"))
    revision_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_studio_revision.id"))
    kind: Mapped[str] = mapped_column(String(12))
    state: Mapped[str] = mapped_column(String(16))
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease: Mapped[str | None] = mapped_column(String(32))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    result: Mapped[dict[str, Any]] = mapped_column(JSONB)


class StudioShoot(_StudioRecord, Base):
    """One immutable preflight and at most one approval. Prompts stay in the submitting process."""

    __tablename__ = "t_ai_studio_shoot"
    __table_args__ = (
        sa.UniqueConstraint("project_id", "request_id", name="uq_studio_shoot_request"),
        sa.UniqueConstraint("project_id", "approval_id", name="uq_studio_shoot_approval"),
        sa.Index("ix_studio_shoot_recent", "project_id", "created_at", "id"),
        sa.Index("ix_studio_shoot_active", "tenant_id", "state", "due_at", postgresql_where=sa.text("state IN ('queued','running','recoverable')")),
        sa.CheckConstraint("state IN ('quoted','queued','running','complete','partial','failed','stopped','uncertain','recoverable')", name="ck_studio_shoot_state"),
        {"schema": "usr_ai"},
    )
    project_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_studio_project.id"))
    revision_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_studio_revision.id"))
    model_id: Mapped[str | None] = mapped_column(String(32))
    approval_id: Mapped[str | None] = mapped_column(String(96))
    state: Mapped[str] = mapped_column(String(16))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease: Mapped[str | None] = mapped_column(String(32))
    scope: Mapped[dict[str, Any]] = mapped_column(JSONB)
    receipt: Mapped[dict[str, Any]] = mapped_column(JSONB)


class StudioSceneRun(_StudioRecord, Base):
    """A frozen selection of scene or cue IDs. Only sanitized outputs survive a pause."""

    __tablename__ = "t_ai_studio_scene_run"
    __table_args__ = (
        sa.UniqueConstraint("project_id", "request_id", name="uq_studio_scene_run_request"),
        sa.CheckConstraint("epoch >= 0 AND stored_bytes >= 0", name="ck_studio_scene_run_progress"),
        sa.Index("ix_studio_scene_run_recent", "project_id", "updated_at", "id"),
        sa.Index("ix_studio_scene_run_active", "tenant_id", "state", "due_at", postgresql_where=sa.text("state IN ('queued','running','pausing','stopping')")),
        sa.CheckConstraint("state IN ('queued','running','pausing','stopping','paused','complete','partial','stopped')", name="ck_studio_scene_run_state"),
        {"schema": "usr_ai"},
    )
    project_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_studio_project.id"))
    revision_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_studio_revision.id"))
    model_id: Mapped[str | None] = mapped_column(String(32))
    epoch: Mapped[int] = mapped_column(Integer)
    stored_bytes: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(16))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease: Mapped[str | None] = mapped_column(String(32))
    scope: Mapped[dict[str, Any]] = mapped_column(JSONB)
    receipt: Mapped[dict[str, Any]] = mapped_column(JSONB)


class _StudioTeamRecord(_StudioRecord):
    project_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_studio_project.id"))
    branch_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_studio_branch.id"))


class StudioMember(_StudioTeamRecord, Base):
    """Admission is tied to a particular active tenant membership, not an address."""

    __tablename__ = "t_ai_studio_member"
    __table_args__ = (
        sa.UniqueConstraint("branch_id", "request_id", name="uq_studio_member_request"),
        sa.Index("uq_studio_member_current", "branch_id", "user_id", unique=True, postgresql_where=sa.text("revoked_at IS NULL")),
        sa.Index("ix_studio_member_inbox", "user_id", "tenant_id", "revoked_at"),
        sa.CheckConstraint("role IN ('editor','reviewer','approver') AND user_id <> owner_id", name="ck_studio_member_role"),
        {"schema": "usr_ai"},
    )
    user_id: Mapped[str] = mapped_column(String(32))
    membership_id: Mapped[str] = mapped_column(String(128))
    role: Mapped[str] = mapped_column(String(16))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StudioCheckout(_StudioTeamRecord, Base):
    """Only the digest of the browser's per-checkout proof is retained."""

    __tablename__ = "t_ai_studio_checkout"
    __table_args__ = (sa.UniqueConstraint("branch_id", name="uq_studio_checkout_branch"), {"schema": "usr_ai"})
    holder_id: Mapped[str] = mapped_column(String(32))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class StudioReview(_StudioTeamRecord, Base):
    """A review never follows a moving branch head. Release freezes the exact reviewed bytes."""

    __tablename__ = "t_ai_studio_review"
    __table_args__ = (
        sa.UniqueConstraint("branch_id", "request_id", name="uq_studio_review_request"),
        sa.UniqueConstraint("revision_id", "media_id", name="uq_studio_review_version"),
        sa.Index("ix_studio_review_recent", "branch_id", "updated_at", "id"),
        sa.CheckConstraint("state IN ('open','changes','approved','published') AND serial > 0", name="ck_studio_review_state"),
        sa.CheckConstraint("kind IN ('review','board')", name="ck_studio_review_kind"),
        {"schema": "usr_ai"},
    )
    revision_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_studio_revision.id"))
    media_id: Mapped[str] = mapped_column(String(32))
    kind: Mapped[str] = mapped_column(String(16))
    title: Mapped[str] = mapped_column(String(120))
    state: Mapped[str] = mapped_column(String(16))
    serial: Mapped[int] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    manifest: Mapped[dict[str, Any]] = mapped_column(JSONB)
    decisions: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)


class StudioReviewPass(_StudioTeamRecord, Base):
    __tablename__ = "t_ai_studio_review_pass"
    __table_args__ = (
        sa.UniqueConstraint("review_id", "request_id", name="uq_studio_pass_request"),
        sa.CheckConstraint("expires_at > created_at", name="ck_studio_pass_window"),
        {"schema": "usr_ai"},
    )
    review_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_studio_review.id"))
    title: Mapped[str] = mapped_column(String(80))
    feedback: Mapped[bool] = mapped_column(Boolean)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StudioReviewNote(_StudioTeamRecord, Base):
    __tablename__ = "t_ai_studio_review_note"
    __table_args__ = (
        sa.UniqueConstraint("review_id", "actor", "request_id", name="uq_studio_note_request"),
        sa.Index("ix_studio_note_thread", "review_id", "thread_id", "created_at"),
        sa.CheckConstraint("start_frame >= 0 AND end_frame > start_frame", name="ck_studio_note_range"),
        {"schema": "usr_ai"},
    )
    review_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_studio_review.id"))
    pass_id: Mapped[str | None] = mapped_column(sa.ForeignKey("usr_ai.t_ai_studio_review_pass.id"))
    thread_id: Mapped[str | None] = mapped_column(sa.ForeignKey("usr_ai.t_ai_studio_review_note.id"))
    actor: Mapped[str] = mapped_column(String(40))
    author: Mapped[str] = mapped_column(String(100))
    start_frame: Mapped[int] = mapped_column(Integer)
    end_frame: Mapped[int] = mapped_column(Integer)
    body: Mapped[str] = mapped_column(String(2000))
    drawing: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    blocking: Mapped[bool] = mapped_column(Boolean)
    resolved_by: Mapped[str | None] = mapped_column(String(32))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class _ArtworkRecord:
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: uuid.uuid4().hex)
    tenant_id: Mapped[str] = mapped_column(String(32))
    owner_id: Mapped[str] = mapped_column(String(32))


class ImageArtwork(_ArtworkRecord, Base):
    __tablename__ = "t_ai_image_artwork"
    __table_args__ = (
        sa.Index("ix_image_artwork_owner", "tenant_id", "owner_id", "updated_at", "id"),
        sa.CheckConstraint("revision > 0 AND state IN ('pending','active','removed')", name="ck_image_artwork_state"),
        {"schema": "usr_ai"},
    )
    title: Mapped[str] = mapped_column(String(160), default="")
    primary_version_id: Mapped[str | None] = mapped_column(String(32))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(16))


class ImageVersion(_ArtworkRecord, Base):
    __tablename__ = "t_ai_image_version"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "owner_id", "batch_id", "output_index", name="uq_image_version_candidate"),
        sa.Index("ix_image_version_work", "artwork_id", "created_at", "id"),
        sa.Index("ix_image_version_parent", "parent_version_id", "created_at", "id"),
        sa.CheckConstraint("state IN ('active','removed')", name="ck_image_version_state"),
        sa.CheckConstraint(
            "(operation = 'compose' AND parent_version_id IS NOT NULL AND batch_id IS NULL AND output_index IS NULL) OR "
            "(operation IN ('import','generate','edit','mask','split') AND batch_id IS NOT NULL AND output_index IS NOT NULL AND output_index >= 0)",
            name="ck_image_version_source",
        ),
        {"schema": "usr_ai"},
    )
    artwork_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_artwork.id"))
    parent_version_id: Mapped[str | None] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_version.id"))
    operation: Mapped[str] = mapped_column(String(16))
    batch_id: Mapped[str | None] = mapped_column(String(32))
    output_index: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    output: Mapped[dict[str, Any]] = mapped_column(JSONB)
    state: Mapped[str] = mapped_column(String(16), default="active")


class ImageArtworkCommand(_ArtworkRecord, Base):
    __tablename__ = "t_ai_image_artwork_command"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "owner_id", "request_id", name="uq_image_artwork_request"),
        sa.Index("ix_image_artwork_command_batch", "batch_id"),
        sa.Index("ix_image_artwork_command_work", "artwork_id", "state"),
        sa.Index("ix_image_artwork_command_due", "state", "updated_at", postgresql_where=sa.text("state IN ('pending','cleanup')")),
        {"schema": "usr_ai"},
    )
    request_id: Mapped[str] = mapped_column(String(96))
    operation: Mapped[str] = mapped_column(String(16))
    fingerprint: Mapped[str] = mapped_column(String(64))
    artwork_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_artwork.id"))
    parent_version_id: Mapped[str | None] = mapped_column(String(32))
    batch_id: Mapped[str | None] = mapped_column(String(32))
    state: Mapped[str] = mapped_column(String(16))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)


class ImageVersionRef(_ArtworkRecord, Base):
    __tablename__ = "t_ai_image_version_ref"
    __table_args__ = (
        sa.CheckConstraint("(version_id IS NULL) <> (command_id IS NULL)", name="ck_image_ref_target"),
        sa.UniqueConstraint("version_id", "role", "ordinal", name="uq_image_version_ref"),
        sa.UniqueConstraint("command_id", "role", "ordinal", name="uq_image_command_ref"),
        sa.Index("ix_image_ref_file", "owner_id", "file_id"),
        sa.Index("ix_image_ref_source", "source_version_id"),
        {"schema": "usr_ai"},
    )
    version_id: Mapped[str | None] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_version.id"))
    command_id: Mapped[str | None] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_artwork_command.id"))
    role: Mapped[str] = mapped_column(String(16))
    ordinal: Mapped[int] = mapped_column(Integer)
    file_id: Mapped[str] = mapped_column(String(32))
    source_version_id: Mapped[str | None] = mapped_column(String(32))


class ImageRender(_ArtworkRecord, Base):
    __tablename__ = "t_ai_image_render"
    __table_args__ = (
        sa.UniqueConstraint("version_id", "purpose", "renderer_version", "spec_digest", name="uq_image_render_spec"),
        sa.Index("ix_image_render_queue", "state", "updated_at", postgresql_where=sa.text("state IN ('queued','running')")),
        sa.CheckConstraint("state IN ('queued','running','ready','failed')", name="ck_image_render_state"),
        {"schema": "usr_ai"},
    )
    version_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_version.id"))
    purpose: Mapped[str] = mapped_column(String(16))
    renderer_version: Mapped[str] = mapped_column(String(64))
    spec_digest: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    file_id: Mapped[str | None] = mapped_column(String(32))
    width: Mapped[int | None] = mapped_column(Integer)
    height: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(48))


class ImageLayoutDraft(_ArtworkRecord, Base):
    """An editable working copy bound to one immutable version. Offers never contain prompts."""

    __tablename__ = "t_ai_image_layout_draft"
    __table_args__ = (
        sa.Index("ix_image_layout_draft_base", "tenant_id", "owner_id", "artwork_id", "base_version_id", "updated_at", "id"),
        sa.CheckConstraint("revision > 0", name="ck_image_layout_draft_revision"),
        {"schema": "usr_ai"},
    )
    artwork_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_artwork.id"))
    base_version_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_version.id"))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    content: Mapped[dict[str, Any]] = mapped_column(JSONB)
    offer: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    candidate: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)


class ImageLayoutTemplate(_ArtworkRecord, Base):
    """One immutable snapshot per ID. Source drafts may be removed independently."""

    __tablename__ = "t_ai_image_layout_template"
    __table_args__ = (
        sa.Index("ix_image_template_work", "tenant_id", "owner_id", "artwork_id", "base_version_id", "created_at", "id"),
        sa.CheckConstraint("source_revision > 0", name="ck_image_template_revision"),
        {"schema": "usr_ai"},
    )
    artwork_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_artwork.id"))
    base_version_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_version.id"))
    source_draft_id: Mapped[str] = mapped_column(String(32))
    source_revision: Mapped[int] = mapped_column(Integer)
    background_batch_id: Mapped[str | None] = mapped_column(String(32))
    name: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    content: Mapped[dict[str, Any]] = mapped_column(JSONB)


class ImageSeries(_ArtworkRecord, Base):
    """Owner-only data rows for a single immutable template."""

    __tablename__ = "t_ai_image_series"
    __table_args__ = (
        sa.Index("ix_image_series_work", "tenant_id", "owner_id", "artwork_id", "template_id", "updated_at"),
        sa.CheckConstraint("revision > 0", name="ck_image_series_revision"),
        {"schema": "usr_ai"},
    )
    artwork_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_artwork.id"))
    template_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_layout_template.id"))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    content: Mapped[dict[str, Any]] = mapped_column(JSONB)


class ImageSeriesRun(_ArtworkRecord, Base):
    """One durable request per plan. A row's receipt and its versions commit together."""

    __tablename__ = "t_ai_image_series_run"
    __table_args__ = (
        sa.UniqueConstraint("series_id", "plan_digest", name="uq_image_series_plan"),
        sa.Index("ix_image_series_due", "state", "due_at", postgresql_where=sa.text("state IN ('queued','running')")),
        sa.CheckConstraint("revision > 0 AND state IN ('queued','running','complete','partial','failed')", name="ck_image_series_run_state"),
        {"schema": "usr_ai"},
    )
    series_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_series.id"))
    revision: Mapped[int] = mapped_column(Integer)
    plan_digest: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease: Mapped[str | None] = mapped_column(String(32))
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)


class ImageProjectAsset(_ArtworkRecord, Base):
    """Adding a pin opts a target artwork into its private cross-work asset shelf."""

    __tablename__ = "t_ai_image_project_asset"
    __table_args__ = (
        sa.Index("ix_image_project_work", "tenant_id", "owner_id", "artwork_id", "created_at"),
        sa.Index("ix_image_project_source", "version_id"),
        sa.CheckConstraint("role IN ('original','product','background','style','composition')", name="ck_image_project_role"),
        {"schema": "usr_ai"},
    )
    artwork_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_artwork.id"))
    version_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_version.id"))
    layer_id: Mapped[str | None] = mapped_column(String(32))
    role: Mapped[str] = mapped_column(String(16))
    digest: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ImageEditDraft(_ArtworkRecord, Base):
    """A private set of instructions against published, immutable versions of one work."""

    __tablename__ = "t_ai_image_edit_draft"
    __table_args__ = (
        sa.Index("ix_image_edit_draft_base", "tenant_id", "owner_id", "artwork_id", "base_version_id", "updated_at", "id"),
        sa.CheckConstraint("revision > 0", name="ck_image_edit_revision"),
        {"schema": "usr_ai"},
    )
    artwork_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_artwork.id"))
    base_version_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_version.id"))
    revision: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    content: Mapped[dict[str, Any]] = mapped_column(JSONB)
    offer: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)


class ImageEditItem(_ArtworkRecord, Base):
    """One approved attempt. A run is an idempotent artwork command, its payment is an ImageBatch."""

    __tablename__ = "t_ai_image_edit_item"
    __table_args__ = (
        sa.UniqueConstraint("run_id", "task_id", name="uq_image_edit_run_task"),
        sa.UniqueConstraint("batch_id", name="uq_image_edit_batch"),
        sa.Index("ix_image_edit_history", "draft_id", "task_id", "created_at", "id"),
        sa.Index("ix_image_edit_due", "state", "created_at", "position", postgresql_where=sa.text("state IN ('waiting','running')")),
        sa.Index("uq_image_edit_active_owner", "tenant_id", "owner_id", unique=True, postgresql_where=sa.text("state = 'running'")),
        sa.CheckConstraint("state IN ('waiting','running','ready','accepted','discarded','failed','unknown','cancelled','removed')", name="ck_image_edit_state"),
        sa.CheckConstraint("revision > 0 AND position BETWEEN 0 AND 5", name="ck_image_edit_position"),
        {"schema": "usr_ai"},
    )
    draft_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_edit_draft.id", ondelete="CASCADE"))
    run_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_artwork_command.id"))
    task_id: Mapped[str] = mapped_column(String(32))
    version_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_version.id"))
    batch_id: Mapped[str | None] = mapped_column(String(32))
    accepted_version_id: Mapped[str | None] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_version.id"))
    revision: Mapped[int] = mapped_column(Integer)
    position: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(16))
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)


class ImageFavorite(_ArtworkRecord, Base):
    __tablename__ = "t_ai_image_favorite"
    __table_args__ = (sa.UniqueConstraint("tenant_id", "owner_id", "version_id", name="uq_image_favorite"), {"schema": "usr_ai"})
    version_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_image_version.id"))


class VideoJob(Base):
    """A durable upstream operation. Results are stored as private, bounded chunks."""

    __tablename__ = "t_ai_video_jobs"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "scope", "owner_id", "request_id", name="uq_video_job_request"),
        sa.Index("ix_video_jobs_due", "scope", "next_poll_at"),
        sa.Index("ix_video_jobs_owner", "tenant_id", "scope", "owner_id", "created_at", "id"),
        sa.CheckConstraint("scope IN ('gateway','platform')", name="ck_video_job_scope"),
        {"schema": "usr_ai"},
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(32))
    scope: Mapped[str] = mapped_column(String(16))
    owner_id: Mapped[str] = mapped_column(String(32))
    key_name: Mapped[str | None] = mapped_column(String(255))
    request_id: Mapped[str] = mapped_column(String(96))
    fingerprint: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(24))
    error_code: Mapped[str | None] = mapped_column(String(64))
    prompt: Mapped[str | None] = mapped_column(Text)
    frame_id: Mapped[str | None] = mapped_column(String(32))
    model_id: Mapped[str] = mapped_column(String(32))
    provider: Mapped[str] = mapped_column(String(128))
    model_name: Mapped[str] = mapped_column(String(255))
    call_name: Mapped[str] = mapped_column(String(512))
    seconds: Mapped[int] = mapped_column(Integer)
    size: Mapped[str] = mapped_column(String(16))
    upstream_id: Mapped[str | None] = mapped_column(String(512))
    next_poll_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_id: Mapped[str | None] = mapped_column(String(32))
    retries: Mapped[int] = mapped_column(Integer, default=0)
    storage_id: Mapped[str | None] = mapped_column(String(32))
    content_size: Mapped[int | None] = mapped_column(BigInteger)
    total_tokens: Mapped[int | None] = mapped_column(BigInteger)
    token_rate: Mapped[Decimal | None] = mapped_column(sa.Numeric(24, 10))
    cost_usd: Mapped[Decimal | None] = mapped_column(sa.Numeric(24, 10))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PlatformImageUsage(Base):
    """One completed platform image attempt. Model identity and cost survive deletion of the registration."""

    __tablename__ = "t_ai_platform_image_usage"
    __table_args__ = (
        sa.Index("ix_platform_image_usage_tenant_actor_time", "tenant_id", "actor_id", "started_at"),
        sa.Index("ix_platform_image_usage_tenant_time", "tenant_id", "started_at"),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(32))
    actor_id: Mapped[str | None] = mapped_column(String(32))
    agent_id: Mapped[str | None] = mapped_column(String(32))
    run_id: Mapped[str | None] = mapped_column(String(128))
    tool_call_id: Mapped[str | None] = mapped_column(String(255))
    source: Mapped[str] = mapped_column(String(16))
    operation: Mapped[str] = mapped_column(String(16))
    model_id: Mapped[str | None] = mapped_column(String(32))
    provider: Mapped[str] = mapped_column(String(128))
    model_name: Mapped[str] = mapped_column(String(255))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    duration_ms: Mapped[int] = mapped_column(BigInteger)
    outcome: Mapped[str] = mapped_column(String(16))
    input_images: Mapped[int] = mapped_column(Integer)
    generated_images: Mapped[int] = mapped_column(Integer)
    total_tokens: Mapped[int | None] = mapped_column(BigInteger)
    usage_details: Mapped[dict[str, Any]] = mapped_column(JSONB)
    cost_usd: Mapped[Decimal | None] = mapped_column(sa.Numeric(20, 10))
    price_source: Mapped[str | None] = mapped_column(String(32))


class TenantModel(BaseModel):
    """A registered model under a provider instance."""

    __tablename__ = "t_ai_tenant_models"
    __table_args__ = (
        sa.UniqueConstraint("instance_id", "model_name", name="uq_instance_model_name"),
        sa.CheckConstraint("status IN ('active', 'inactive')", name="ck_tenant_model_status"),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: uuid.uuid4().hex)
    registration_order: Mapped[int] = mapped_column(BigInteger, sa.Identity(always=True), nullable=False)
    provider_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_tenant_model_providers.id", ondelete="RESTRICT", name="fk_tenant_model_provider"), nullable=False, index=True)
    instance_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_tenant_model_instances.id", ondelete="RESTRICT"), nullable=False, index=True)
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    model_type: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(8), nullable=False, default="active", server_default="active")
    extra: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    used_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    @property
    def model_types(self) -> list[str]:
        return [name for name, bit in MODEL_TYPE_BITS.items() if self.model_type & bit]

    @property
    def max_tokens(self) -> int:
        return self.extra.get("max_tokens", 8192)

    @property
    def is_tools(self) -> bool:
        return self.extra.get("is_tools") is True


class TenantLangfuse(BaseModel):
    __tablename__ = "t_ai_tenant_langfuse"
    __table_args__ = {"schema": "usr_ai"}

    tenant_id: Mapped[str] = mapped_column(String(32), primary_key=True, index=True, nullable=False)
    secret_key: Mapped[str] = mapped_column(String(2048), index=False, nullable=False, doc="SECRET KEY")
    public_key: Mapped[str] = mapped_column(String(2048), index=False, nullable=False, doc="PUBLIC KEY")
    host: Mapped[str] = mapped_column(String(128), index=False, nullable=False, doc="HOST")

    def __str__(self):
        # Mimicking the original __str__ method, but f-string is more Pythonic
        return f"Langfuse tenant_id: {self.tenant_id}, host: {self.host}"

    def to_dict(self):
        # You can customize this if you want a different representation
        # than the default BaseModel.to_dict() or if you want to exclude sensitive fields.
        # For example, to exclude secret_key from general dictionary conversions:
        return {"tenant_id": self.tenant_id, "public_key": self.public_key, "host": self.host}


# ===== AI Guard domain models =====


class GuardService(BaseModel):
    __tablename__ = "t_guard_services"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    code: Mapped[str] = mapped_column(String(128), index=True, nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, index=False, nullable=True)
    service_type: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    enabled_dimensions: Mapped[list] = mapped_column(JSONB, index=False, nullable=False, default=list)
    enabled_labels: Mapped[list] = mapped_column(JSONB, index=False, nullable=False, default=list)
    policy_config: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default=dict)
    cache_enabled: Mapped[bool] = mapped_column(Boolean, index=True, nullable=False, default=True)
    timeout_ms: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=1000)
    total_requests: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    blocked_requests: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    created_by: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1")


class GuardServiceLibrary(BaseModel):
    __tablename__ = "t_guard_service_libraries"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    service_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    library_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, index=True, nullable=False, default=True)
    priority: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    library_type: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)
    apply_to_dimensions: Mapped[list] = mapped_column(JSONB, index=False, nullable=False, default=list)
    apply_to_labels: Mapped[list] = mapped_column(JSONB, index=False, nullable=False, default=list)
    config: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default=dict)
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    created_by: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1")


class GuardRule(BaseModel):
    __tablename__ = "t_guard_rules"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    label_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    rule_type: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    content: Mapped[str] = mapped_column(Text, index=True, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    match_mode: Mapped[str] = mapped_column(String(16), index=True, nullable=False)
    case_sensitive: Mapped[bool] = mapped_column(Boolean, index=True, nullable=False, default=False)
    config: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default=dict)
    weight: Mapped[float] = mapped_column(Float, index=True, nullable=False, default=0.0)
    priority: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    source: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, index=False, nullable=True)
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    created_by: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1")


class GuardLog(BaseModel):
    __tablename__ = "t_guard_logs"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    service_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    service_code: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    chat_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    user_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    content: Mapped[str | None] = mapped_column(Text, index=False, nullable=True)
    content_hash: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    content_length: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    content_preview: Mapped[str | None] = mapped_column(String(500), index=False, nullable=True)
    is_blocked: Mapped[bool] = mapped_column(Boolean, index=True, nullable=False, default=False)
    risk_score: Mapped[float] = mapped_column(Float, index=True, nullable=False, default=0.0)
    content_risk_level: Mapped[str | None] = mapped_column(String(16), index=True, nullable=True)
    content_results: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default=dict)
    sensitive_level: Mapped[str | None] = mapped_column(String(8), index=True, nullable=True)
    sensitive_results: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default=dict)
    attack_level: Mapped[str | None] = mapped_column(String(16), index=True, nullable=True)
    attack_results: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default=dict)
    customized_hits: Mapped[list] = mapped_column(JSONB, index=False, nullable=False, default=list)
    risk_words: Mapped[list] = mapped_column(JSONB, index=False, nullable=False, default=list)
    sensitive_data: Mapped[list] = mapped_column(JSONB, index=False, nullable=False, default=list)
    action_taken: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)
    action_detail: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default=dict)
    source_type: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    source_id: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True)
    client_ip: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    user_agent: Mapped[str | None] = mapped_column(Text, index=False, nullable=True)
    process_time_ms: Mapped[int | None] = mapped_column(Integer, index=True, nullable=True)
    cloud_service_used: Mapped[bool] = mapped_column(Boolean, index=True, nullable=False, default=False)


class GuardLibraryItem(BaseModel):
    __tablename__ = "t_guard_library_items"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    library_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    content: Mapped[str] = mapped_column(Text, index=True, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    content_type: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    item_metadata: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default=dict)
    hit_count: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    last_hit_time: Mapped[datetime | None] = mapped_column(DateTime, index=True, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1")


class GuardLibrary(BaseModel):
    __tablename__ = "t_guard_libraries"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    library_type: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, index=False, nullable=True)
    category: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    tags: Mapped[list] = mapped_column(JSONB, index=False, nullable=False, default=list)
    config: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default=dict)
    item_count: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    hit_count: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    last_hit_time: Mapped[datetime | None] = mapped_column(DateTime, index=True, nullable=True)
    version: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=1)
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    created_by: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1")


class GuardLabel(BaseModel):
    __tablename__ = "t_guard_labels"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    dimension_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    code: Mapped[str] = mapped_column(String(64), index=True, nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, index=False, nullable=True)
    cloud_label: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    cloud_label_type: Mapped[str] = mapped_column(String(16), index=True, nullable=False)
    detection_ranges: Mapped[list] = mapped_column(JSONB, index=False, nullable=False, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, index=True, nullable=False, default=True)
    risk_score: Mapped[float] = mapped_column(Float, index=True, nullable=False, default=0.0)
    risk_level: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    sensitive_level: Mapped[str | None] = mapped_column(String(8), index=True, nullable=True)
    action: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    action_config: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default=dict)
    sort_order: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    created_by: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1")


class GuardLabelLibrary(BaseModel):
    __tablename__ = "t_guard_label_libraries"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    label_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    library_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, index=True, nullable=False, default=True)
    priority: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    config: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default=dict)
    conditions: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default=dict)
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    created_by: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1")


class GuardDimension(BaseModel):
    __tablename__ = "t_guard_dimensions"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    code: Mapped[str] = mapped_column(String(64), index=True, nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, index=False, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, index=True, nullable=False, default=True)
    config: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default=dict)
    sort_order: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    created_by: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1")


class CompilationTemplateGroup(BaseModel):
    """Ordered template children change atomically with their group, keeping stable child IDs."""

    __tablename__ = "t_ai_compilation_template_groups"
    __table_args__ = (sa.UniqueConstraint("tenant_id", "name", name="uq_compilation_group_name"), {"schema": "usr_ai"})
    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, default=lambda: uuid.uuid4().hex)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(String(1024), nullable=False, default="")
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    templates: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)


class CompilationRow(Base):
    """Only manifests in this table are visible to compiled document readers."""

    __tablename__ = "t_ai_compilation_rows"
    __table_args__ = (sa.Index("ix_compilation_scope", "tenant_id", "kb_id", "domain", "doc_id"), {"schema": "usr_ai"})
    tenant_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    kb_id: Mapped[str] = mapped_column(String(32), sa.ForeignKey("usr_ai.t_ai_knowledgebases.id", ondelete="CASCADE"), primary_key=True)
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    domain: Mapped[str] = mapped_column(String(16), nullable=False)
    doc_id: Mapped[str] = mapped_column(String(32), nullable=False)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


class CompilationVersion(Base):
    """Immutable revisions of a generated or manually edited artifact."""

    __tablename__ = "t_ai_compilation_versions"
    __table_args__ = (sa.Index("ix_compilation_version_file", "tenant_id", "kb_id", "file_id", "create_time"), {"schema": "usr_ai"})
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: uuid.uuid4().hex)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    kb_id: Mapped[str] = mapped_column(String(32), sa.ForeignKey("usr_ai.t_ai_knowledgebases.id", ondelete="CASCADE"), nullable=False)
    file_id: Mapped[str] = mapped_column(String(128), nullable=False)
    author_id: Mapped[str] = mapped_column(String(32), nullable=False)
    message: Mapped[str] = mapped_column(String(512), nullable=False)
    create_time: Mapped[int] = mapped_column(BigInteger, nullable=False, default=get_timestamp_ms)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


class Knowledgebase(BaseModel):
    __tablename__ = "t_ai_knowledgebases"
    __table_args__ = (
        sa.Index("idx_kb_tenant_name_ci", "tenant_id", text("lower(name)"), unique=True, postgresql_where=text("status = '1'")),
        {"schema": "usr_ai"},
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    avatar: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="avatar base64 string")
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), index=True, nullable=False, doc="KB name")
    language: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, default="English", doc="English|Chinese")
    description: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="KB description")
    embd_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False, doc="default embedding model ID")
    tenant_embd_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="registered embedding model ID")
    permission: Mapped[str] = mapped_column(String(16), index=True, nullable=False, default="me", doc="me|team")
    created_by: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    doc_num: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    token_num: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    chunk_num: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    similarity_threshold: Mapped[float] = mapped_column(Float, index=True, nullable=False, default=0.2)
    vector_similarity_weight: Mapped[float] = mapped_column(Float, index=True, nullable=False, default=0.3)
    parser_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, default=ParserType.NAIVE.value, doc="default parser ID")
    pipeline_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="Pipeline ID")
    parser_config: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default={"pages": [[1, 1000000]], "table_context_size": 0, "image_context_size": 0})
    pagerank: Mapped[int] = mapped_column(Integer, index=False, nullable=False, default=0)

    graphrag_task_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="Graph RAG task ID")
    graphrag_task_finish_at: Mapped[datetime | None] = mapped_column(DateTime, index=True, nullable=True)
    raptor_task_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="RAPTOR task ID")
    raptor_task_finish_at: Mapped[datetime | None] = mapped_column(DateTime, index=True, nullable=True)
    mindmap_task_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="Mindmap task ID")
    mindmap_task_finish_at: Mapped[datetime | None] = mapped_column(DateTime, index=True, nullable=True)
    artifact_task_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    artifact_task_finish_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    skill_task_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    skill_task_finish_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    structure_graph_task_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    structure_graph_task_finish_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    structure_mindmap_task_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    structure_mindmap_task_finish_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    timeline_task_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    timeline_task_finish_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    session_graph_task_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    session_graph_task_finish_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    session_essence_task_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    session_essence_task_finish_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    structure_task_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    structure_task_finish_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1", doc="is it validate(0: wasted，1: validate)")


class Document(BaseModel):
    __tablename__ = "t_ai_documents"
    __table_args__ = {"schema": "usr_ai"}
    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    thumbnail: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="thumbnail base64 string")
    kb_id: Mapped[str] = mapped_column(String(256), index=True, nullable=False)
    parser_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="default parser ID")
    pipeline_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="Pipeline ID")
    parser_config: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default={"pages": [[1, 1000000]], "table_context_size": 0, "image_context_size": 0})
    source_type: Mapped[str] = mapped_column(String(128), index=True, nullable=False, default="local", doc="where dose this document come from")
    type: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="file extension")
    created_by: Mapped[str] = mapped_column(String, index=True, nullable=False, doc="who created it")
    name: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True, doc="file name")
    location: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True, doc="where dose it store")
    size: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    auth: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="attribution of data rights and responsibilities")
    token_num: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    chunk_num: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    progress: Mapped[float] = mapped_column(Float, index=True, nullable=False, default=0)
    progress_msg: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, default="", doc="process message")
    process_begin_at: Mapped[datetime | None] = mapped_column(DateTime, index=True, nullable=True)
    process_duration: Mapped[float] = mapped_column(Float, index=False, nullable=False, default=0)
    meta_fields: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default={})
    suffix: Mapped[str] = mapped_column(String(32), index=True, nullable=False, default="", doc="The real file extension suffix")
    content_hash: Mapped[str] = mapped_column(String(32), index=True, nullable=False, default="", doc="xxhash128 of document content for change detection")
    run: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="0", doc="start to run processing or cancel.(1: run it; 2: cancel)")
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1", doc="is it validate(0: wasted，1: validate)")


class DocumentMetadata(BaseModel):
    """Independent metadata table — decouples metadata from Document.meta_fields.

    For Milvus backend: metadata truth lives here instead of Document.meta_fields.
    For ES/Infinity backends: metadata lives in docStoreConn sidecar index, but this
    table is still the canonical model definition.
    """

    __tablename__ = "t_ai_document_metadata"
    __table_args__ = (
        sa.Index("ix_doc_meta_tenant_kb", "tenant_id", "kb_id"),
        sa.Index("ix_doc_meta_kb", "kb_id"),
        {"schema": "usr_ai"},
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False, doc="same as document id")
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    kb_id: Mapped[str] = mapped_column(String(32), nullable=False)
    meta_fields: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default={})
    table_metadata_state: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=sa.text("'{}'::jsonb"))


class File(BaseModel):
    __tablename__ = "t_ai_files"
    __table_args__ = {"schema": "usr_ai"}
    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    parent_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="parent folder id")
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="tenant id")
    created_by: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="who created it")
    name: Mapped[str] = mapped_column(String(255), index=True, nullable=False, doc="file name or folder name")
    location: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True, doc="where dose it store")
    size: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0)
    type: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    source_type: Mapped[str] = mapped_column(String(128), index=True, nullable=False, default="", doc="where dose this document come from")

    def to_dict(self):
        return {
            "id": self.id,
            "parent_id": self.parent_id,
            "tenant_id": self.tenant_id,
            "created_by": self.created_by,
            "name": self.name,
            "location": self.location,
            "size": self.size,
            "type": self.type,
            "source_type": self.source_type,
        }


class File2Document(BaseModel):
    __tablename__ = "t_ai_file2documents"
    __table_args__ = {"schema": "usr_ai"}
    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    file_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="file id")
    document_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="document id")


class FileCommit(BaseModel):
    """Immutable complete folder snapshot, ordered within its tenant scope."""

    __tablename__ = "t_ai_file_commits"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "folder_id", "sequence", name="uq_file_commits_scope_sequence"),
        sa.CheckConstraint("sequence >= 1", name="ck_file_commits_sequence"),
        sa.CheckConstraint("file_count >= 0", name="ck_file_commits_file_count"),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    folder_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    parent_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    message: Mapped[str] = mapped_column(String(512), nullable=False, default="", server_default="")
    author_id: Mapped[str] = mapped_column(String(32), nullable=False)
    file_count: Mapped[int] = mapped_column(Integer, nullable=False)
    tree_state: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


class FileCommitItem(BaseModel):
    """Change receipt belonging to an immutable folder snapshot."""

    __tablename__ = "t_ai_file_commit_items"
    __table_args__ = (
        sa.UniqueConstraint("commit_id", "file_id", name="uq_file_commit_items_commit_file"),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    commit_id: Mapped[str] = mapped_column(String(32), sa.ForeignKey("usr_ai.t_ai_file_commits.id", ondelete="RESTRICT"), index=True, nullable=False)
    file_id: Mapped[str] = mapped_column(String(32), nullable=False)
    operation: Mapped[str] = mapped_column(String(16), nullable=False)
    old_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    new_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    old_location: Mapped[str | None] = mapped_column(String(255), nullable=True)
    new_location: Mapped[str | None] = mapped_column(String(255), nullable=True)
    old_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    new_name: Mapped[str | None] = mapped_column(String(255), nullable=True)


class Task(BaseModel):
    __tablename__ = "t_ai_tasks"
    __table_args__ = {"schema": "usr_ai"}
    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    doc_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    from_page: Mapped[int] = mapped_column(Integer, index=False, nullable=False, default=0)
    to_page: Mapped[int] = mapped_column(Integer, index=False, nullable=False, default=MAXIMUM_TASK_PAGE_NUMBER)
    task_type: Mapped[str] = mapped_column(String(32), index=False, nullable=False, default="")
    begin_at: Mapped[datetime | None] = mapped_column(DateTime, index=True, nullable=True)
    process_duration: Mapped[float] = mapped_column(Float, index=False, nullable=False, default=0)
    progress: Mapped[float] = mapped_column(Float, index=True, nullable=False, default=0)
    progress_msg: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, default="", doc="process message")
    retry_count: Mapped[int | None] = mapped_column(Integer, index=False, nullable=True, default=0)
    digest: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, default="", doc="task digest")
    chunk_ids: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, default="", doc="chunk ids")
    priority: Mapped[int] = mapped_column(Integer, index=False, nullable=False, default=0)


class Dialog(BaseModel):
    __tablename__ = "t_ai_dialogs"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    name: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True, doc="dialog application name")
    description: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="Dialog description")
    icon: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="icon base64 string")
    language: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, default="English", doc="English|Chinese")
    llm_id: Mapped[str] = mapped_column(String(128), index=False, nullable=False, doc="default llm ID")
    tenant_llm_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="registered model ID")
    llm_setting: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default={"temperature": 0.1, "top_p": 0.3, "frequency_penalty": 0.7, "presence_penalty": 0.4, "max_tokens": 512})
    prompt_type: Mapped[str] = mapped_column(String(16), index=True, nullable=False, default="simple", doc="simple|advanced")
    prompt_config: Mapped[dict] = mapped_column(
        JSONB,
        index=False,
        nullable=False,
        default={"system": "", "prologue": "Hi! I'm your assistant. What can I do for you?", "parameters": [], "empty_response": "Sorry! No relevant content was found in the knowledge base!"},
    )
    meta_data_filter: Mapped[dict | None] = mapped_column(JSONB, index=False, nullable=True, default={})
    similarity_threshold: Mapped[float] = mapped_column(Float, index=False, nullable=False, default=0.2)
    vector_similarity_weight: Mapped[float] = mapped_column(Float, index=False, nullable=False, default=0.3)
    top_n: Mapped[int] = mapped_column(Integer, index=False, nullable=False, default=6)
    top_k: Mapped[int] = mapped_column(Integer, index=False, nullable=False, default=1024)
    do_refer: Mapped[str] = mapped_column(String(1), index=False, nullable=False, default="1", doc="it needs to insert reference index into answer or not")
    rerank_id: Mapped[str | None] = mapped_column(String(128), index=False, nullable=True, doc="default rerank model ID")
    tenant_rerank_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="default tenant rerank row id")
    kb_ids: Mapped[list] = mapped_column(JSONB, index=False, nullable=False, default=[])
    search_mode: Mapped[dict | None] = mapped_column(JSONB, index=False, nullable=True, doc="search mode configuration: hybrid, sparse, dense, or fusion")
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1", doc="is it validate(0: wasted，1: validate)")


class ChatChannel(BaseModel):
    """Tenant-owned external chat provider connection.

    The core columns intentionally mirror the upstream ``chat_channel`` shape,
    while credentials and execution bindings live in dedicated tables.
    """

    __tablename__ = "t_ai_chat_channels"
    __table_args__ = (
        sa.UniqueConstraint(
            "id",
            "tenant_id",
            name="uq_chat_channels_tenant_scope",
        ),
        sa.UniqueConstraint(
            "id",
            "tenant_id",
            "channel",
            name="uq_chat_channels_identity_scope",
        ),
        sa.CheckConstraint("status IN (0, 1)", name="ck_chat_channels_status"),
        sa.CheckConstraint("generation >= 1", name="ck_chat_channels_generation"),
        sa.Index("ix_chat_channels_tenant_channel", "tenant_id", "channel"),
        sa.Index("ix_chat_channels_tenant_status", "tenant_id", "status"),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    channel: Mapped[str] = mapped_column(String(128), nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    chat_id: Mapped[str | None] = mapped_column(String(32), nullable=True, default=None)
    status: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))


class ChannelSecret(BaseModel):
    """Encrypted provider credential envelope for one channel connection."""

    __tablename__ = "t_ai_channel_secrets"
    __table_args__ = (
        sa.UniqueConstraint("channel_id", name="uq_channel_secrets_channel_id"),
        sa.CheckConstraint("version >= 1", name="ck_channel_secrets_version"),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    channel_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey("usr_ai.t_ai_chat_channels.id", ondelete="CASCADE"),
        nullable=False,
    )
    ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    key_id: Mapped[str] = mapped_column(String(128), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))


class ChannelBinding(BaseModel):
    """Desired execution target and policy for a channel connection."""

    __tablename__ = "t_ai_channel_bindings"
    __table_args__ = (
        sa.UniqueConstraint("channel_id", name="uq_channel_bindings_channel_id"),
        sa.CheckConstraint(
            "target_type IN ('multirag.canvas_agent', 'multirag.dialog')",
            name="ck_channel_bindings_target_type",
        ),
        sa.CheckConstraint(
            "(target_type = 'multirag.canvas_agent' AND target_revision_id IS NOT NULL) OR (target_type = 'multirag.dialog' AND target_revision_id IS NULL)",
            name="ck_channel_bindings_revision",
        ),
        sa.CheckConstraint("generation >= 1", name="ck_channel_bindings_generation"),
        sa.Index("ix_channel_bindings_enabled", "enabled"),
        sa.Index("ix_channel_bindings_target", "target_type", "target_id"),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    channel_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey("usr_ai.t_ai_chat_channels.id", ondelete="CASCADE"),
        nullable=False,
    )
    target_type: Mapped[str] = mapped_column(String(64), nullable=False)
    target_id: Mapped[str] = mapped_column(String(32), nullable=False)
    target_revision_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    policy: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=sa.false())
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))


class ChannelRuntimeStatus(BaseModel):
    """Last observed runtime state reported by a channel runner."""

    __tablename__ = "t_ai_channel_runtime_status"
    __table_args__ = (
        sa.UniqueConstraint("binding_id", name="uq_channel_runtime_status_binding_id"),
        sa.CheckConstraint("observed_generation >= 0", name="ck_channel_runtime_observed_generation"),
        sa.CheckConstraint(
            "state IN ('waiting', 'starting', 'connected', 'stopping', 'stopped', 'error')",
            name="ck_channel_runtime_state",
        ),
        sa.Index("ix_channel_runtime_state_heartbeat", "state", "heartbeat_at"),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    binding_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey("usr_ai.t_ai_channel_bindings.id", ondelete="CASCADE"),
        nullable=False,
    )
    observed_generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="waiting", server_default=text("'waiting'"))
    runner_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)


class Conversation(BaseModel):
    __tablename__ = "t_ai_conversations"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    dialog_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    name: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True, doc="conversation name")
    message: Mapped[list | None] = mapped_column(JSONB, index=False, nullable=True)
    reference: Mapped[list | None] = mapped_column(JSONB, index=False, nullable=True, default=[])
    user_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="user_id")


class APIToken(BaseModel):
    __tablename__ = "t_ai_api_tokens"
    __table_args__ = {"schema": "usr_ai"}

    tenant_id: Mapped[str] = mapped_column(String(32), primary_key=True, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(20), nullable=False, doc="Token名称")
    description: Mapped[str | None] = mapped_column(Text, nullable=True, doc="Token描述")
    token: Mapped[str] = mapped_column(String(255), primary_key=True, index=True, nullable=False)
    dialog_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)
    source: Mapped[str | None] = mapped_column(String(16), index=True, nullable=True, doc="none|agent|dialog")
    beta: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True)


class API4Conversation(BaseModel):
    __tablename__ = "t_ai_api4conversations"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    name: Mapped[str | None] = mapped_column(String(255), index=False, nullable=True, doc="conversation name")
    dialog_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    user_id: Mapped[str] = mapped_column(String(255), index=True, nullable=False, doc="user_id")
    exp_user_id: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True, doc="exp_user_id")
    message: Mapped[list | None] = mapped_column(JSONB, index=False, nullable=True)
    reference: Mapped[list | None] = mapped_column(JSONB, index=False, nullable=True, default=[])
    tokens: Mapped[int] = mapped_column(Integer, index=False, nullable=False, default=0, server_default=text("0"))
    source: Mapped[str | None] = mapped_column(String(16), index=True, nullable=True, doc="none|agent|dialog")
    dsl: Mapped[dict | None] = mapped_column(JSONB, index=False, nullable=True, default={})
    duration: Mapped[float] = mapped_column(Float, index=True, nullable=False, default=0, server_default=text("0"))
    round: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0, server_default=text("0"))
    thumb_up: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=0, server_default=text("0"))
    errors: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, default=None, doc="errors")
    version_title: Mapped[str | None] = mapped_column(String(255), index=False, nullable=True, doc="canvas version title when session created")


class AgentExecutionOrigin(BaseModel):
    """MultiRAG-owned immutable execution provenance for a Web Agent session."""

    __tablename__ = "t_ai_agent_execution_origins"
    __table_args__ = (
        sa.CheckConstraint("execution_mode IN ('draft', 'published')", name="ck_agent_execution_origin_mode"),
        sa.CheckConstraint("(execution_mode = 'published' AND agent_revision_id IS NOT NULL) OR (execution_mode = 'draft' AND agent_revision_id IS NULL)", name="ck_agent_execution_origin_revision"),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(String(32), sa.ForeignKey("usr_ai.t_ai_api4conversations.id", ondelete="CASCADE"), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    platform_user_id: Mapped[str] = mapped_column(String(32), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(32), nullable=False)
    execution_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    agent_revision_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    snapshot_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    snapshot_dsl: Mapped[dict] = mapped_column(JSONB, nullable=False)


class ChannelCanvasCandidate(BaseModel):
    """MultiRAG-owned ownership metadata for a private Canvas execution."""

    __tablename__ = "t_ai_channel_canvas_candidates"
    __table_args__ = (
        sa.UniqueConstraint(
            "candidate_session_id",
            name="uq_channel_canvas_candidates_session",
        ),
        sa.UniqueConstraint(
            "owner_token",
            name="uq_channel_canvas_candidates_owner",
        ),
        sa.CheckConstraint(
            "state IN ('active', 'finalizing')",
            name="ck_channel_canvas_candidates_state",
        ),
        sa.CheckConstraint(
            "public_session_id IS NULL OR public_session_id <> candidate_session_id",
            name="ck_channel_canvas_candidates_distinct_sessions",
        ),
        sa.CheckConstraint(
            "(public_session_id IS NULL AND source_fingerprint IS NULL AND publish_user_id IS NOT NULL) "
            "OR (public_session_id IS NOT NULL AND source_fingerprint IS NOT NULL "
            "AND publish_user_id IS NULL AND publish_exp_user_id IS NULL AND publish_name IS NULL)",
            name="ck_channel_canvas_candidates_identity",
        ),
        sa.Index(
            "ix_channel_canvas_candidates_state_expiry",
            "state",
            "expires_at",
            "candidate_session_id",
        ),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    candidate_session_id: Mapped[str] = mapped_column(
        String(32),
        sa.ForeignKey(
            "usr_ai.t_ai_api4conversations.id",
            ondelete="CASCADE",
        ),
        nullable=False,
    )
    owner_token: Mapped[str] = mapped_column(String(32), nullable=False)
    target_id: Mapped[str] = mapped_column(String(32), nullable=False)
    public_session_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    source_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    state: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="active",
        server_default=text("'active'"),
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    publish_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    publish_exp_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    publish_name: Mapped[str | None] = mapped_column(String(255), nullable=True)


class UserCanvas(BaseModel):
    __tablename__ = "t_ai_user_canvases"
    __table_args__ = (sa.Index("idx_user_canvas_user_category_title", "user_id", "canvas_category", "title", unique=True), {"schema": "usr_ai"})

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    avatar: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="avatar base64 string")
    user_id: Mapped[str] = mapped_column(String(255), index=True, nullable=False, doc="user_id")
    title: Mapped[str | None] = mapped_column(String(255), index=False, nullable=True, doc="Canvas title")
    permission: Mapped[str] = mapped_column(String(16), index=True, nullable=False, default="me", doc="me|team")
    release: Mapped[bool] = mapped_column(Boolean, index=True, nullable=False, default=False, doc="is released")
    description: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="Canvas description")
    canvas_type: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="Canvas type")
    canvas_category: Mapped[str] = mapped_column(String(32), index=True, nullable=False, default="agent_canvas", doc="Canvas category: agent_canvas|dataflow_canvas")
    tags: Mapped[str] = mapped_column(String(512), index=True, nullable=False, default="", server_default=text("''"), doc="Comma-separated Agent tags")
    dsl: Mapped[dict | None] = mapped_column(JSONB, index=False, nullable=True, default={})


class CanvasTemplate(BaseModel):
    __tablename__ = "t_ai_canvas_templates"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    avatar: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="avatar base64 string")
    title: Mapped[dict | None] = mapped_column(JSONB, index=False, nullable=True, default=dict, doc="Canvas title")
    description: Mapped[dict | None] = mapped_column(JSONB, index=False, nullable=True, default=dict, doc="Canvas description")
    canvas_type: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="Canvas type")
    canvas_types: Mapped[list | None] = mapped_column(JSONB, index=False, nullable=True, default=list, doc="Canvas types")
    canvas_category: Mapped[str] = mapped_column(String(32), index=True, nullable=False, default="agent_canvas", doc="Canvas category: agent_canvas|dataflow_canvas")
    dsl: Mapped[dict | None] = mapped_column(JSONB, index=False, nullable=True, default={})


class WritingProject(BaseModel):
    __tablename__ = "t_ai_writing_projects"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    user_input: Mapped[str] = mapped_column(Text, index=False, nullable=False, doc="用户输入的需求")
    content_type: Mapped[str] = mapped_column(String(255), index=True, nullable=False, doc="文案类型")
    language_style: Mapped[str] = mapped_column(String(255), index=True, nullable=False, doc="语言风格")
    word_count: Mapped[int] = mapped_column(Integer, index=False, nullable=False, doc="文章篇幅/预期字数")
    reference: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="用户提供的参考信息")
    model: Mapped[str] = mapped_column(String(128), index=True, nullable=False, default="gpt-4o", doc="使用的模型")
    title: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True, doc="文章标题")
    user_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="所属用户ID")
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1", doc="状态(0:已删除,1:有效)")

    def to_dict(self):
        return {
            "id": self.id,
            "user_input": self.user_input,
            "content_type": self.content_type,
            "language_style": self.language_style,
            "word_count": self.word_count,
            "model": self.model,
            "title": self.title,
            "reference": self.reference,
            "user_id": self.user_id,
        }


class WritingChapter(BaseModel):
    __tablename__ = "t_ai_writing_chapters"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    project_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="所属项目ID")
    title: Mapped[str] = mapped_column(String(255), index=True, nullable=False, doc="章节标题")
    summary: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="章节摘要")
    level: Mapped[int] = mapped_column(Integer, index=False, nullable=False, default=1, doc="章节层级(1:主章节,2:子章节)")
    parent_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="父章节ID")
    order_index: Mapped[int] = mapped_column(Integer, index=False, nullable=False, default=0, doc="排序索引")
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1", doc="状态(0:已删除,1:有效)")

    def to_dict(self):
        return {"id": self.id, "project_id": self.project_id, "title": self.title, "summary": self.summary, "level": self.level, "parent_id": self.parent_id, "order_index": self.order_index}


class WritingReferenceMaterial(BaseModel):
    __tablename__ = "t_ai_writing_references"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    chapter_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="所属章节ID")
    title: Mapped[str] = mapped_column(String(255), index=True, nullable=False, doc="参考资料标题")
    content: Mapped[str] = mapped_column(Text, index=False, nullable=False, doc="参考资料内容")
    source: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True, doc="来源(URL或文件名)")
    type: Mapped[str] = mapped_column(String(32), index=True, nullable=False, default="text", doc="类型(text,url,file)")
    order_index: Mapped[int] = mapped_column(Integer, index=False, nullable=False, default=0, doc="排序索引")
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1", doc="状态(0:已删除,1:有效)")

    def to_dict(self):
        return {"id": self.id, "chapter_id": self.chapter_id, "title": self.title, "content": self.content, "source": self.source, "type": self.type, "order_index": self.order_index}


class WritingChapterContent(BaseModel):
    __tablename__ = "t_ai_writing_contents"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    chapter_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="所属章节ID", unique=True)
    content: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="章节内容")
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1", doc="状态(0:已删除,1:有效)")

    def to_dict(self):
        return {"id": self.id, "chapter_id": self.chapter_id, "content": self.content}


class AskDataHistory(BaseModel):
    __tablename__ = "t_ai_ask_data_history"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    conversation_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="conversation_id")
    ask_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="ask_id")
    user_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="user_id")
    data: Mapped[str] = mapped_column(Text, index=False, nullable=False, doc="data")  # 前端用于展示的数据
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1", doc="状态(0:已删除,1:有效)")
    user_question: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="用户问题")
    round_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="用于标识对话轮次的ID")
    processed_semantic_layer: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="该问题构建的语义层")
    sql_info: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="生成的SQL及执行SQL的结果还有其他信息")

    def to_dict(self):
        """序列化方法"""
        return {
            "id": self.id,
            "conversation_id": self.conversation_id,
            "ask_id": self.ask_id,
            "user_id": self.user_id,
            "data": self.data,
            "status": self.status,
            "create_time": self.create_time,
            "update_time": self.update_time,
            "user_question": self.user_question,
            "round_id": self.round_id,
            "processed_semantic_layer": self.processed_semantic_layer,
            "sql_info": self.sql_info,
        }


# ===== API环境管理相关表 =====


class ApiEnvironment(BaseModel):
    """API环境表"""

    __tablename__ = "t_ai_api_environments"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="租户ID")
    name: Mapped[str] = mapped_column(String(100), index=True, nullable=False, doc="环境名称")
    description: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="环境描述")
    base_url: Mapped[str] = mapped_column(String(500), index=True, nullable=False, doc="前置URL/基础URL")
    is_default: Mapped[bool] = mapped_column(Boolean, index=True, nullable=False, default=False, doc="是否默认环境")
    is_global: Mapped[bool] = mapped_column(Boolean, index=True, nullable=False, default=False, doc="是否全局环境")
    status: Mapped[str] = mapped_column(String(1), index=True, nullable=False, default="1", doc="状态(0:禁用,1:启用)")

    def to_dict(self):
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "name": self.name,
            "description": self.description,
            "base_url": self.base_url,
            "is_default": self.is_default,
            "is_global": self.is_global,
            "status": self.status,
            "create_time": self.create_time,
            "update_time": self.update_time,
            "create_date": self.create_date,
            "update_date": self.update_date,
        }


class ApiEnvironmentVariable(BaseModel):
    """API环境变量表"""

    __tablename__ = "t_ai_api_environment_variables"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    environment_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="环境ID")
    key_name: Mapped[str] = mapped_column(String(100), index=True, nullable=False, doc="变量名")
    key_value: Mapped[str] = mapped_column(Text, index=False, nullable=False, doc="变量值")
    description: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="变量描述")
    is_secret: Mapped[bool] = mapped_column(Boolean, index=True, nullable=False, default=False, doc="是否敏感信息")
    variable_type: Mapped[str] = mapped_column(String(20), index=True, nullable=False, default="string", doc="变量类型(string,number,boolean)")
    status: Mapped[str] = mapped_column(String(1), index=True, nullable=False, default="1", doc="状态(0:禁用,1:启用)")

    def to_dict(self):
        return {
            "id": self.id,
            "environment_id": self.environment_id,
            "key_name": self.key_name,
            "key_value": self.key_value,
            "description": self.description,
            "is_secret": self.is_secret,
            "variable_type": self.variable_type,
            "status": self.status,
            "create_time": self.create_time,
            "update_time": self.update_time,
            "create_date": self.create_date,
            "update_date": self.update_date,
        }


class GlobalApiEnvironment(BaseModel):
    """全局预设API环境表"""

    __tablename__ = "t_ai_global_api_environments"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    name: Mapped[str] = mapped_column(String(100), index=True, nullable=False, doc="环境名称")
    description: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="环境描述")
    server_url: Mapped[str | None] = mapped_column(String(500), index=True, nullable=True, doc="服务器URL")
    variables: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default=dict, doc="预设变量")
    is_active: Mapped[bool] = mapped_column(Boolean, index=True, nullable=False, default=True, doc="是否启用")
    status: Mapped[str] = mapped_column(String(1), index=True, nullable=False, default="1", doc="状态(0:禁用,1:启用)")

    def to_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "server_url": self.server_url,
            "variables": self.variables,
            "is_active": self.is_active,
            "status": self.status,
            "create_time": self.create_time,
            "update_time": self.update_time,
            "create_date": self.create_date,
            "update_date": self.update_date,
        }


class UserCanvasVersion(BaseModel):
    __tablename__ = "t_ai_user_canvas_version"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    user_canvas_id: Mapped[str] = mapped_column(String(255), index=True, nullable=False, doc="user_canvas_id")

    title: Mapped[str | None] = mapped_column(String(255), index=False, nullable=True, doc="Canvas title")
    description: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="Canvas description")
    release: Mapped[bool] = mapped_column(Boolean, index=True, nullable=False, default=False, doc="is released")
    dsl: Mapped[dict | None] = mapped_column(JSONB, index=False, nullable=True, default={})


class MCPServer(BaseModel):
    __tablename__ = "t_ai_mcp_server"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    name: Mapped[str] = mapped_column(String(255), index=True, nullable=False, doc="MCP Server name")
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    url: Mapped[str] = mapped_column(String(2048), index=False, nullable=False, doc="MCP Server URL")
    server_type: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="MCP Server type")
    description: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="MCP Server description")
    variables: Mapped[dict | None] = mapped_column(JSONB, index=False, nullable=True, default=dict, doc="MCP Server variables")
    headers: Mapped[dict | None] = mapped_column(JSONB, index=False, nullable=True, default=dict, doc="MCP Server additional request headers")


class ToolsData(BaseModel):
    __tablename__ = "tools_data"
    __table_args__ = {"schema": "usr_ai"}

    flow_id: Mapped[str] = mapped_column(String(255), primary_key=True, index=True, nullable=False)
    user_id: Mapped[str] = mapped_column(String(255), primary_key=True, index=True, nullable=False)
    meta_data: Mapped[str | None] = mapped_column(Text, nullable=True)
    final_data: Mapped[str | None] = mapped_column(Text, nullable=True)


class Search(BaseModel):
    """
    搜索配置表
    """

    __tablename__ = "t_ai_search"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    avatar: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="avatar base64 string")
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="租户ID")
    name: Mapped[str] = mapped_column(String(128), index=True, nullable=False, doc="Search name")
    description: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="Search description")
    created_by: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="创建人")
    search_config: Mapped[dict] = mapped_column(
        JSONB,
        index=False,
        nullable=False,
        default=lambda: {
            "kb_ids": [],
            "doc_ids": [],
            "similarity_threshold": 0.2,
            "vector_similarity_weight": 0.3,
            "use_kg": False,
            # rerank settings
            "rerank_id": "",
            "top_k": 1024,
            # chat settings
            "summary": False,
            "chat_id": "",
            # Leave it here for reference, don't need to set default values
            "llm_setting": {
                # "temperature": 0.1,
                # "top_p": 0.3,
                # "frequency_penalty": 0.7,
                # "presence_penalty": 0.4,
            },
            "chat_settingcross_languages": [],
            "highlight": False,
            "keyword": False,
            "web_search": False,
            "related_search": False,
            "query_mindmap": False,
        },
        doc="搜索配置",
    )
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1", doc="是否有效(0: 已删除, 1: 有效)")

    def to_dict(self):
        return {
            "id": self.id,
            "avatar": self.avatar,
            "tenant_id": self.tenant_id,
            "name": self.name,
            "description": self.description,
            "created_by": self.created_by,
            "search_config": self.search_config,
            "status": self.status,
            "create_time": self.create_time,
            "update_time": self.update_time,
        }

    def __str__(self):
        return self.name


class SourceRecoveryRecord(BaseModel):
    """Durable source intent independent of producer and Redis transactions."""

    __tablename__ = "t_document_source_recovery"
    __table_args__ = (sa.UniqueConstraint("document_id", "task_id", name="uq_document_source_recovery_task"), {"schema": "usr_ai"})

    id: Mapped[str] = mapped_column(String(32), primary_key=True, nullable=False)
    document_id: Mapped[str] = mapped_column(String(32), nullable=False)
    task_id: Mapped[str] = mapped_column(String(32), nullable=False)
    wire: Mapped[str] = mapped_column(Text, nullable=False)


class PipelineOperationLog(BaseModel):
    __tablename__ = "t_pipeline_operation_log"
    __table_args__ = {"schema": "usr_ai"}
    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    document_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    kb_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    pipeline_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="Pipeline ID")
    pipeline_title: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True, doc="Pipeline title")
    parser_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="Parser ID")
    document_name: Mapped[str] = mapped_column(String(255), index=True, nullable=False, doc="File name")
    document_suffix: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="File suffix")
    document_type: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="Document type")
    source_from: Mapped[str] = mapped_column(String(128), index=True, nullable=False, doc="Source")
    progress: Mapped[float] = mapped_column(Float, index=True, nullable=False, default=0)
    progress_msg: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, default="", doc="process message")
    process_begin_at: Mapped[datetime | None] = mapped_column(DateTime, index=True, nullable=True)
    process_duration: Mapped[float] = mapped_column(Float, index=False, nullable=False, default=0)
    dsl: Mapped[dict | None] = mapped_column(JSONB, index=False, nullable=True, default=dict)
    task_type: Mapped[str] = mapped_column(String(32), index=True, nullable=False, default="")
    operation_status: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="Operation status")
    avatar: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="avatar base64 string")
    status: Mapped[str | None] = mapped_column(String(1), index=True, nullable=True, default="1", doc="is it validate(0: wasted, 1: validate)")


class Connector(BaseModel):
    """数据源连接器"""

    __tablename__ = "t_ai_connectors"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="Tenant ID")
    name: Mapped[str] = mapped_column(String(128), index=False, nullable=False, doc="Search name")
    source: Mapped[str] = mapped_column(String(128), index=True, nullable=False, doc="Data source")
    input_type: Mapped[str] = mapped_column(String(128), index=True, nullable=False, doc="poll/event/..")
    config: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, default=dict)
    refresh_freq: Mapped[int] = mapped_column(Integer, index=False, nullable=False, default=5)
    prune_freq: Mapped[int] = mapped_column(Integer, index=False, nullable=False, default=5)
    timeout_secs: Mapped[int] = mapped_column(Integer, index=False, nullable=False, default=1740)
    indexing_start: Mapped[datetime | None] = mapped_column(DateTime, index=True, nullable=True)
    status: Mapped[str | None] = mapped_column(String(16), index=True, nullable=True, default="0", doc="Processing status")

    def __str__(self):
        return self.name

    def to_dict(self):
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "name": self.name,
            "source": self.source,
            "input_type": self.input_type,
            "config": self.config,
            "refresh_freq": self.refresh_freq,
            "prune_freq": self.prune_freq,
            "timeout_secs": self.timeout_secs,
            "indexing_start": self.indexing_start,
            "status": self.status,
            "create_time": self.create_time,
            "update_time": self.update_time,
        }


class Connector2Kb(BaseModel):
    """连接器与知识库关联表"""

    __tablename__ = "t_ai_connector2kb"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    connector_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="Connector ID")
    kb_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="Knowledgebase ID")
    auto_parse: Mapped[str] = mapped_column(String(1), nullable=False, default="1", doc="Auto parse (0: disabled, 1: enabled)")

    def to_dict(self):
        return {"id": self.id, "connector_id": self.connector_id, "kb_id": self.kb_id, "auto_parse": self.auto_parse}


# ==================== RAG Evaluation Tables ====================


class EvaluationDataset(BaseModel):
    """Ground truth dataset for RAG evaluation"""

    __tablename__ = "t_ai_evaluation_datasets"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="Tenant ID")
    name: Mapped[str] = mapped_column(String(255), index=True, nullable=False, doc="Dataset name")
    description: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="Dataset description")
    kb_ids: Mapped[list] = mapped_column(JSONB, index=False, nullable=False, default=list, doc="Knowledge base IDs to evaluate against")
    created_by: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="Creator user ID")
    status: Mapped[str] = mapped_column(String(1), index=True, nullable=False, default="1", doc="1=valid, 0=invalid")

    def to_dict(self):
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "name": self.name,
            "description": self.description,
            "kb_ids": self.kb_ids,
            "created_by": self.created_by,
            "status": self.status,
            "create_time": self.create_time,
            "update_time": self.update_time,
        }


class EvaluationCase(BaseModel):
    """Individual test case in an evaluation dataset"""

    __tablename__ = "t_ai_evaluation_cases"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    dataset_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="FK to evaluation_datasets")
    question: Mapped[str] = mapped_column(Text, index=False, nullable=False, doc="Test question")
    reference_answer: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="Optional ground truth answer")
    relevant_doc_ids: Mapped[list | None] = mapped_column(JSONB, index=False, nullable=True, doc="Expected relevant document IDs")
    relevant_chunk_ids: Mapped[list | None] = mapped_column(JSONB, index=False, nullable=True, doc="Expected relevant chunk IDs")
    case_metadata: Mapped[dict | None] = mapped_column(JSONB, index=False, nullable=True, doc="Additional context/tags")

    def to_dict(self):
        return {
            "id": self.id,
            "dataset_id": self.dataset_id,
            "question": self.question,
            "reference_answer": self.reference_answer,
            "relevant_doc_ids": self.relevant_doc_ids,
            "relevant_chunk_ids": self.relevant_chunk_ids,
            "case_metadata": self.case_metadata,
            "create_time": self.create_time,
        }


class EvaluationRun(BaseModel):
    """A single evaluation run"""

    __tablename__ = "t_ai_evaluation_runs"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    dataset_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="FK to evaluation_datasets")
    dialog_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="Dialog configuration being evaluated")
    name: Mapped[str] = mapped_column(String(255), index=False, nullable=False, doc="Run name")
    config_snapshot: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, doc="Dialog config at time of evaluation")
    metrics_summary: Mapped[dict | None] = mapped_column(JSONB, index=False, nullable=True, doc="Aggregated metrics")
    run_status: Mapped[str] = mapped_column(String(32), index=True, nullable=False, default="PENDING", doc="PENDING/RUNNING/COMPLETED/FAILED")
    created_by: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="User who started the run")
    complete_time: Mapped[int | None] = mapped_column(BigInteger, index=True, nullable=True, doc="Completion timestamp")

    def to_dict(self):
        return {
            "id": self.id,
            "dataset_id": self.dataset_id,
            "dialog_id": self.dialog_id,
            "name": self.name,
            "config_snapshot": self.config_snapshot,
            "metrics_summary": self.metrics_summary,
            "run_status": self.run_status,
            "created_by": self.created_by,
            "create_time": self.create_time,
            "complete_time": self.complete_time,
        }


class EvaluationResult(BaseModel):
    """Result for a single test case in an evaluation run"""

    __tablename__ = "t_ai_evaluation_results"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    run_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="FK to evaluation_runs")
    case_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="FK to evaluation_cases")
    generated_answer: Mapped[str] = mapped_column(Text, index=False, nullable=False, doc="Generated answer")
    retrieved_chunks: Mapped[list] = mapped_column(JSONB, index=False, nullable=False, doc="Chunks that were retrieved")
    metrics: Mapped[dict] = mapped_column(JSONB, index=False, nullable=False, doc="All computed metrics")
    execution_time: Mapped[float] = mapped_column(Float, index=False, nullable=False, doc="Response time in seconds")
    token_usage: Mapped[dict | None] = mapped_column(JSONB, index=False, nullable=True, doc="Prompt/completion tokens")

    def to_dict(self):
        return {
            "id": self.id,
            "run_id": self.run_id,
            "case_id": self.case_id,
            "generated_answer": self.generated_answer,
            "retrieved_chunks": self.retrieved_chunks,
            "metrics": self.metrics,
            "execution_time": self.execution_time,
            "token_usage": self.token_usage,
            "create_time": self.create_time,
        }


class SyncLogs(BaseModel):
    """同步日志表"""

    __tablename__ = "t_ai_sync_logs"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    connector_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="Connector ID")
    task_type: Mapped[str] = mapped_column(String(32), index=True, nullable=False, default="sync", server_default="sync")
    status: Mapped[str] = mapped_column(String(128), index=True, nullable=False, doc="Processing status")
    from_beginning: Mapped[str | None] = mapped_column(String(1), index=False, nullable=True, default="0")
    new_docs_indexed: Mapped[int] = mapped_column(Integer, index=False, nullable=False, default=0)
    total_docs_indexed: Mapped[int] = mapped_column(Integer, index=False, nullable=False, default=0)
    docs_removed_from_index: Mapped[int] = mapped_column(Integer, index=False, nullable=False, default=0)
    error_msg: Mapped[str] = mapped_column(Text, index=False, nullable=False, default="", doc="process message")
    error_count: Mapped[int] = mapped_column(Integer, index=False, nullable=False, default=0)
    full_exception_trace: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, default="", doc="process message")
    time_started: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True, nullable=True)
    poll_range_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True, nullable=True, doc="UTC synchronization cursor")
    poll_range_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True, nullable=True, doc="UTC synchronization window end")
    kb_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="Knowledgebase ID")

    def to_dict(self):
        return {
            "id": self.id,
            "connector_id": self.connector_id,
            "task_type": self.task_type,
            "status": self.status,
            "from_beginning": self.from_beginning,
            "new_docs_indexed": self.new_docs_indexed,
            "total_docs_indexed": self.total_docs_indexed,
            "docs_removed_from_index": self.docs_removed_from_index,
            "error_msg": self.error_msg,
            "error_count": self.error_count,
            "full_exception_trace": self.full_exception_trace,
            "time_started": self.time_started,
            "poll_range_start": self.poll_range_start,
            "poll_range_end": self.poll_range_end,
            "kb_id": self.kb_id,
            "create_time": self.create_time,
            "update_time": self.update_time,
        }


class Memory(BaseModel):
    """Memory数据集模型

    用于管理和存储AI记忆数据集，支持多种记忆类型（raw/semantic/episodic/procedural）
    """

    __tablename__ = "t_ai_memories"
    __table_args__ = {"schema": "usr_ai"}

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    name: Mapped[str] = mapped_column(String(128), index=True, nullable=False, doc="Memory name")
    avatar: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="Avatar base64 string")
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False, doc="Tenant ID")
    memory_type: Mapped[int] = mapped_column(Integer, index=True, nullable=False, default=1, doc="Bit flags (LSB->MSB): 1=raw, 2=semantic, 4=episodic, 8=procedural. E.g., 5 enables raw + episodic.")
    storage_type: Mapped[str] = mapped_column(String(32), index=True, nullable=False, default="table", doc="Storage type: table|graph")
    embd_id: Mapped[str] = mapped_column(String(128), index=False, nullable=False, doc="Embedding model ID")
    tenant_embd_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="registered embedding model ID")
    llm_id: Mapped[str] = mapped_column(String(128), index=False, nullable=False, doc="Chat model ID")
    tenant_llm_id: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True, doc="tenant llm row id")
    permissions: Mapped[str] = mapped_column(String(16), index=True, nullable=False, default="me", doc="Permission scope: me|team")
    description: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="Memory description")
    memory_size: Mapped[int] = mapped_column(Integer, index=False, nullable=False, default=5242880, doc="Maximum memory size in bytes (default 5MB)")
    forgetting_policy: Mapped[str] = mapped_column(String(32), index=False, nullable=False, default="FIFO", doc="Forgetting policy: LRU|FIFO")
    temperature: Mapped[float] = mapped_column(Float, index=False, nullable=False, default=0.5, doc="LLM temperature")
    system_prompt: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="System prompt")
    user_prompt: Mapped[str | None] = mapped_column(Text, index=False, nullable=True, doc="User prompt")

    def to_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "avatar": self.avatar,
            "tenant_id": self.tenant_id,
            "memory_type": self.memory_type,
            "storage_type": self.storage_type,
            "embd_id": self.embd_id,
            "tenant_embd_id": self.tenant_embd_id,
            "llm_id": self.llm_id,
            "tenant_llm_id": self.tenant_llm_id,
            "permissions": self.permissions,
            "description": self.description,
            "memory_size": self.memory_size,
            "forgetting_policy": self.forgetting_policy,
            "temperature": self.temperature,
            "system_prompt": self.system_prompt,
            "user_prompt": self.user_prompt,
            "create_time": self.create_time,
            "create_date": self.create_date,
            "update_time": self.update_time,
            "update_date": self.update_date,
        }


class SystemSettings(BaseModel):
    """系统设置模型

    用于存储全局系统配置项，支持按名称查询和更新
    """

    __tablename__ = "t_ai_system_settings"
    __table_args__ = {"schema": "usr_ai"}

    name: Mapped[str] = mapped_column(String(128), primary_key=True, index=False, nullable=False, doc="Setting name")
    source: Mapped[str] = mapped_column(String(32), nullable=False, index=False, doc="Setting type (e.g. config)")
    data_type: Mapped[str] = mapped_column(String(32), nullable=False, index=False, doc="Data type (e.g. bool, string, integer)")
    value: Mapped[str] = mapped_column(Text, nullable=False, doc="Configuration value (JSON, string, etc.)")


"""
拥有权限，采用这种方式
"""
# def init_database_tables():
#     # 需要创建的 schema 名称
#     schema_name = 'usr_ai'
#
#     # # 检查并创建 schema
#     # with engine.connect() as connection:
#     #     connection.execute(text(f"CREATE SCHEMA IF NOT EXISTS {schema_name}"))
#     #
#     #     connection.execute(text("COMMIT"))  # 提交创建schema的事务
#
#     # 检查 schema 是否存在
#     schema_exists = False
#     try:
#         with engine.connect() as connection:
#             result = connection.execute(text(
#                 "SELECT schema_name FROM information_schema.schemata WHERE schema_name = :schema_name"
#             ), {"schema_name": schema_name})
#             schema_exists = result.fetchone() is not None
#
#         # 如果 schema 不存在，则创建 schema
#         if not schema_exists:
#             logging.info(f"Schema {schema_name} does not exist. Creating schema...")
#             with engine.connect() as connection:
#                 connection.execute(text(f"CREATE SCHEMA {schema_name}"))
#                 connection.execute(text("COMMIT"))
#             logging.info(f"Schema {schema_name} created successfully.")
#         else:
#             logging.info(f"Schema {schema_name} already exists. Skipping schema creation.")
#
#     except OperationalError as e:
#         logging.exception(f"OperationalError while checking or creating schema: {e}")
#         return f"OperationalError: {str(e)}"
#
#     # # 构建相对路径到 alembic.ini 和迁移脚本目录
#     # current_dir = os.path.dirname(__file__)
#     # alembic_ini_path = os.path.join(current_dir, '..', '..', 'configs', 'alembic.ini')
#     # migrations_path = os.path.join(current_dir, '..', '..', 'configs', 'alembic')
#     #
#     # # 执行 Alembic 迁移
#     # alembic_cfg = Config(r"E:\Project\python\study\RAG\configs\alembic.ini")
#     # print("Generated SQLAlchemy URL:", str(engine.url))
#     # alembic_cfg.set_main_option("sqlalchemy.url", str(engine.url))
#     # alembic_cfg.set_main_option("script_location", r"E:\Project\python\study\RAG\configs\alembic")
#     #
#     # try:
#     #     LOGGER.info("Starting Alembic migration...")
#     #     command.upgrade(alembic_cfg, "head")
#     #     LOGGER.info("Alembic migration completed successfully.")
#     # except UnicodeDecodeError as e:
#     #     LOGGER.error(f"UnicodeDecodeError: {e}")
#     #     raise
#     # except Exception as e:
#     #     LOGGER.exception(f"Alembic migration failed: {e}")
#     #     raise
#
#     # 获取现有表列表
#     inspector = sa_inspect(engine)
#     existing_tables = inspector.get_table_names(schema=schema_name)
#     members = inspect.getmembers(sys.modules[__name__], inspect.isclass)
#     table_objs = []
#     create_failed_list = []
#
#     for name, obj in members:
#         if obj != BaseModel and issubclass(obj, BaseModel):
#             table_objs.append(obj)
#             logging.info(f"Start creating table {obj.__name__} in schema {schema_name}")
#             try:
#                 # 检查表是否存在并创建表
#                 if obj.__tablename__ not in existing_tables:
#                     obj.__table__.create(bind=engine, checkfirst=True)
#                     logging.info(f"Successfully created table: {obj.__name__}")
#             except OperationalError as e:
#                 logging.exception(f"Error creating table {obj.__name__}: {e}")
#                 create_failed_list.append(obj.__name__)
#
#     if create_failed_list:
#         logging.error(f"Failed to create tables: {create_failed_list}")
#         raise Exception(f"Failed to create tables: {create_failed_list}")

"""
没有权限，采用这种方式
"""


class PythonSkillCoreSpace(BaseModel):
    """Python-owned upstream-compatible directory space; independent from Go."""

    __tablename__ = "t_ai_python_skill_spaces"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "id", name="uq_python_skill_core_tenant"),
        sa.Index("uq_python_skill_core_name", "tenant_id", "name", unique=True, postgresql_where=sa.text("state::text <> 'deleted'::text")),
        sa.CheckConstraint("state IN ('active','deleting','delete_failed','deleted')", name="ck_python_skill_core_state"),
        {"schema": "usr_ai"},
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    folder_id: Mapped[str] = mapped_column(String(32), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="active", server_default="active")
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1, server_default="1")
    cleanup: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")


class PythonSkillCoreConfig(BaseModel):
    __tablename__ = "t_ai_python_skill_search_configs"
    __table_args__ = (
        sa.UniqueConstraint("space_id", name="uq_python_skill_core_config"),
        sa.ForeignKeyConstraint(["tenant_id", "space_id"], ["usr_ai.t_ai_python_skill_spaces.tenant_id", "usr_ai.t_ai_python_skill_spaces.id"], name="fk_python_skill_core_config"),
        {"schema": "usr_ai"},
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    space_id: Mapped[str] = mapped_column(String(32), nullable=False)
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    index_data: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")


class SkillSpace(BaseModel):
    __tablename__ = "t_ai_skill_spaces"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "id", name="uq_skill_space_tenant_id"),
        sa.Index("uq_skill_space_live_name", "tenant_id", "name_key", unique=True, postgresql_where=sa.text("deleted_at IS NULL")),
        sa.CheckConstraint("state IN ('active','deleting','delete_failed','deleted')", name="ck_skill_space_state"),
        sa.CheckConstraint("(state = 'deleted') = (deleted_at IS NOT NULL)", name="ck_skill_space_tombstone"),
        sa.CheckConstraint("backend_owner IN ('python','go')", name="ck_skill_space_owner"),
        sa.CheckConstraint("revision > 0", name="ck_skill_space_revision"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "id", "active_generation_id"],
            ["usr_ai.t_ai_skill_index_generations.tenant_id", "usr_ai.t_ai_skill_index_generations.space_id", "usr_ai.t_ai_skill_index_generations.id"],
            name="fk_skill_space_generation",
            use_alter=True,
            deferrable=True,
            initially="DEFERRED",
        ),
        {"schema": "usr_ai"},
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    created_by: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    name_key: Mapped[str] = mapped_column(String(384), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    root_folder_id: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    backend_owner: Mapped[str] = mapped_column(String(8), nullable=False)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1, server_default="1")
    active_generation_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Skill(BaseModel):
    __tablename__ = "t_ai_skills"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "id", name="uq_skill_tenant_id"),
        sa.Index("uq_skill_live_name", "space_id", "name", unique=True, postgresql_where=sa.text("deleted_at IS NULL")),
        sa.ForeignKeyConstraint(["tenant_id", "space_id"], ["usr_ai.t_ai_skill_spaces.tenant_id", "usr_ai.t_ai_skill_spaces.id"], name="fk_skill_space"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "id", "active_version_id"],
            ["usr_ai.t_ai_skill_versions.tenant_id", "usr_ai.t_ai_skill_versions.skill_id", "usr_ai.t_ai_skill_versions.id"],
            name="fk_skill_active_version",
            use_alter=True,
            deferrable=True,
            initially="DEFERRED",
        ),
        sa.CheckConstraint("state IN ('active','deleting','delete_failed','deleted')", name="ck_skill_state"),
        sa.CheckConstraint("(state = 'deleted') = (deleted_at IS NOT NULL)", name="ck_skill_tombstone"),
        sa.CheckConstraint("revision > 0", name="ck_skill_revision"),
        {"schema": "usr_ai"},
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    space_id: Mapped[str] = mapped_column(String(32), nullable=False)
    folder_id: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    tags: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    active_version_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1, server_default="1")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SkillVersion(BaseModel):
    __tablename__ = "t_ai_skill_versions"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "id", name="uq_skill_version_tenant_id"),
        sa.UniqueConstraint("tenant_id", "skill_id", "id", name="uq_skill_version_binding"),
        sa.UniqueConstraint("skill_id", "version", name="uq_skill_version_name"),
        sa.ForeignKeyConstraint(["tenant_id", "skill_id"], ["usr_ai.t_ai_skills.tenant_id", "usr_ai.t_ai_skills.id"], name="fk_skill_version_skill"),
        sa.CheckConstraint("state IN ('staging','installed','install_failed','deleting','delete_failed','deleted')", name="ck_skill_version_state"),
        sa.CheckConstraint("(state = 'deleted') = (deleted_at IS NOT NULL)", name="ck_skill_version_tombstone"),
        sa.CheckConstraint("index_state IN ('unindexed','indexing','ready','failed')", name="ck_skill_version_index_state"),
        sa.CheckConstraint("file_count >= 0 AND file_count <= 1000 AND total_size >= 0 AND total_size <= 52428800", name="ck_skill_version_size"),
        sa.CheckConstraint("source_kind = 'local'", name="ck_skill_version_source"),
        {"schema": "usr_ai"},
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    skill_id: Mapped[str] = mapped_column(String(32), nullable=False)
    folder_id: Mapped[str] = mapped_column(String(32), nullable=False)
    version: Mapped[str] = mapped_column(String(128), nullable=False)
    content_digest: Mapped[str] = mapped_column(sa.CHAR(64), nullable=False)
    manifest: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    source_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    index_state: Mapped[str] = mapped_column(String(24), nullable=False)
    file_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    total_size: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SkillVersionFile(BaseModel):
    __tablename__ = "t_ai_skill_version_files"
    __table_args__ = (
        sa.UniqueConstraint("version_id", "relative_path", name="uq_skill_version_file_path"),
        sa.UniqueConstraint("file_id", name="uq_skill_version_file_id"),
        sa.ForeignKeyConstraint(["tenant_id", "version_id"], ["usr_ai.t_ai_skill_versions.tenant_id", "usr_ai.t_ai_skill_versions.id"], name="fk_skill_file_version"),
        sa.CheckConstraint("size >= 0 AND size <= 5242880", name="ck_skill_file_size"),
        {"schema": "usr_ai"},
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    version_id: Mapped[str] = mapped_column(String(32), nullable=False)
    file_id: Mapped[str] = mapped_column(String(32), nullable=False)
    relative_path: Mapped[str] = mapped_column(String(512), nullable=False)
    content_digest: Mapped[str] = mapped_column(sa.CHAR(64), nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    media_type: Mapped[str] = mapped_column(String(128), nullable=False)


class SkillSearchConfig(BaseModel):
    __tablename__ = "t_ai_skill_search_configs"
    __table_args__ = (
        sa.UniqueConstraint("space_id", name="uq_skill_config_space"),
        sa.ForeignKeyConstraint(["tenant_id", "space_id"], ["usr_ai.t_ai_skill_spaces.tenant_id", "usr_ai.t_ai_skill_spaces.id"], name="fk_skill_config_space"),
        sa.CheckConstraint("top_k BETWEEN 1 AND 100 AND vector_weight BETWEEN 0 AND 1 AND similarity_threshold BETWEEN 0 AND 1 AND revision > 0", name="ck_skill_config_values"),
        sa.CheckConstraint(
            "jsonb_typeof(fields) = 'object' AND fields ?& ARRAY['name','tags','description','content'] AND fields - ARRAY['name','tags','description','content'] = '{}'::jsonb AND (jsonb_typeof(fields->'name') = 'object' AND jsonb_typeof(fields->'name'->'enabled') = 'boolean' AND jsonb_typeof(fields->'name'->'weight') = 'number' AND (fields->'name'->>'weight')::numeric BETWEEN 0 AND 10) AND (jsonb_typeof(fields->'tags') = 'object' AND jsonb_typeof(fields->'tags'->'enabled') = 'boolean' AND jsonb_typeof(fields->'tags'->'weight') = 'number' AND (fields->'tags'->>'weight')::numeric BETWEEN 0 AND 10) AND (jsonb_typeof(fields->'description') = 'object' AND jsonb_typeof(fields->'description'->'enabled') = 'boolean' AND jsonb_typeof(fields->'description'->'weight') = 'number' AND (fields->'description'->>'weight')::numeric BETWEEN 0 AND 10) AND (jsonb_typeof(fields->'content') = 'object' AND jsonb_typeof(fields->'content'->'enabled') = 'boolean' AND jsonb_typeof(fields->'content'->'weight') = 'number' AND (fields->'content'->>'weight')::numeric BETWEEN 0 AND 10) AND (((fields->'name'->>'enabled')::boolean AND (fields->'name'->>'weight')::numeric > 0) OR ((fields->'tags'->>'enabled')::boolean AND (fields->'tags'->>'weight')::numeric > 0) OR ((fields->'description'->>'enabled')::boolean AND (fields->'description'->>'weight')::numeric > 0) OR ((fields->'content'->>'enabled')::boolean AND (fields->'content'->>'weight')::numeric > 0))",
            name="ck_skill_config_fields",
        ),
        {"schema": "usr_ai"},
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    space_id: Mapped[str] = mapped_column(String(32), nullable=False)
    embedding_model_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    rerank_model_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    top_k: Mapped[int] = mapped_column(Integer, nullable=False)
    vector_weight: Mapped[float] = mapped_column(Float, nullable=False)
    similarity_threshold: Mapped[float] = mapped_column(Float, nullable=False)
    fields: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1, server_default="1")


class SkillIndexGeneration(BaseModel):
    __tablename__ = "t_ai_skill_index_generations"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "space_id", "id", name="uq_skill_generation_binding"),
        sa.ForeignKeyConstraint(["tenant_id", "space_id"], ["usr_ai.t_ai_skill_spaces.tenant_id", "usr_ai.t_ai_skill_spaces.id"], name="fk_skill_generation_space"),
        sa.CheckConstraint("state IN ('building','active','retired','failed','cleanup_failed','deleted')", name="ck_skill_generation_state"),
        sa.CheckConstraint("dimension >= 0 AND config_revision > 0 AND source_revision > 0", name="ck_skill_generation_values"),
        {"schema": "usr_ai"},
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    space_id: Mapped[str] = mapped_column(String(32), nullable=False)
    config_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    dimension: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    index_name: Mapped[str] = mapped_column(String(128), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    error: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)


class SkillOperation(BaseModel):
    __tablename__ = "t_ai_skill_operations"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "kind", "idempotency_key", name="uq_skill_operation_key"),
        sa.ForeignKeyConstraint(["tenant_id", "space_id"], ["usr_ai.t_ai_skill_spaces.tenant_id", "usr_ai.t_ai_skill_spaces.id"], name="fk_skill_operation_space"),
        sa.CheckConstraint("backend_owner IN ('python','go')", name="ck_skill_operation_owner"),
        sa.CheckConstraint("state IN ('pending','running','succeeded','partial','failed')", name="ck_skill_operation_state"),
        sa.CheckConstraint("kind IN ('install','activate','reindex','delete_version','delete_skill','delete_space','delete_skills','delete_spaces')", name="ck_skill_operation_kind"),
        sa.CheckConstraint("phase IN ('staging','sealed','indexing','cleaning','done')", name="ck_skill_operation_phase"),
        sa.CheckConstraint("attempts >= 0 AND revision > 0", name="ck_skill_operation_values"),
        sa.Index("ix_skill_operation_claim", "backend_owner", "state", "next_attempt_at"),
        {"schema": "usr_ai"},
    )
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    space_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    resource_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    backend_owner: Mapped[str] = mapped_column(String(8), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False)
    phase: Mapped[str] = mapped_column(String(32), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_hash: Mapped[str] = mapped_column(sa.CHAR(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    progress: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    result: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    error: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1, server_default="1")


class GatewayModelSetting(BaseModel):
    """How the model gateway serves one registered model, when someone changed it.

    Every registered model of a connected provider is in the gateway catalog;
    a row exists only once its switch, alias, preference or limits were set.
    Without a row the model follows ``GatewaySetting.new_models_enabled``.
    ``model_id`` is the registered model identity and deliberately not a
    foreign key: a deleted model leaves an inert row behind.
    """

    __tablename__ = "t_ai_gateway_model_settings"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "model_id", name="uq_gateway_model_settings_tenant_model"),
        sa.CheckConstraint(
            "(rpm_limit IS NULL OR rpm_limit > 0) AND (tpm_limit IS NULL OR tpm_limit > 0) AND (max_parallel_requests IS NULL OR max_parallel_requests > 0)",
            name="ck_gateway_model_settings_limits",
        ),
        # Not unique: models given the same alias are the deployments of that name.
        sa.Index("ix_gateway_model_settings_tenant_alias", "tenant_id", "alias", postgresql_where=text("alias IS NOT NULL")),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    model_id: Mapped[str] = mapped_column(String(32), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=sa.true())
    # An extra name callers may use; NULL means the generated names only.
    alias: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Owns the bare and provider-qualified names among models sharing a name.
    preferred: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=sa.false())
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Limits shared by every key that uses this model; NULL means unlimited.
    rpm_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tpm_limit: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    max_parallel_requests: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Routing among the deployments of a shared name, as LiteLLM's ``weight`` and ``order``:
    # the lowest order is tried first, and weight divides traffic within one order.
    weight: Mapped[int | None] = mapped_column(Integer, nullable=True)
    deployment_order: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The operator's price in USD per token, under LiteLLM's field names; NULL uses LiteLLM's cost map.
    input_cost_per_token: Mapped[Decimal | None] = mapped_column(sa.Numeric(20, 12), nullable=True)
    output_cost_per_token: Mapped[Decimal | None] = mapped_column(sa.Numeric(20, 12), nullable=True)
    cache_read_input_token_cost: Mapped[Decimal | None] = mapped_column(sa.Numeric(20, 12), nullable=True)
    created_by: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_by: Mapped[str | None] = mapped_column(String(32), nullable=True)


class GatewaySetting(BaseModel):
    """Tenant-wide model gateway settings; a missing row means the defaults."""

    __tablename__ = "t_ai_gateway_settings"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", name="uq_gateway_settings_tenant"),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    # Whether models without their own switch are open to the gateway.
    new_models_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=sa.true())
    # Names callers use that are no model here (a coding agent's own model names), and the model each stands for:
    # ``[{"pattern": "claude-opus*", "model": "qwen-max"}]``; the first pattern that matches decides.
    model_routes: Mapped[list[dict[str, str]] | None] = mapped_column(JSONB, nullable=True)
    # The search service behind web searches the gateway runs for callers' models:
    # ``{"provider": "tavily", "api_key": "...", "api_base": "...", "max_results": 5}``; NULL when none is set up.
    web_search: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    updated_by: Mapped[str | None] = mapped_column(String(32), nullable=True)


class GatewayKey(BaseModel):
    """MultiRAG-owned caller credential for the model gateway.

    Only the SHA-256 digest of the key is stored. ``id`` is the public key
    identifier that request logs refer to; names are unique among keys that
    have not been revoked, so a rotated key can reuse its name.

    Scope: ``allow_all_models`` covers every open model; otherwise the key may
    call the open models of ``allowed_instance_ids`` (whole connections,
    including models opened later) and ``allowed_model_ids`` (a snapshot of
    registered model ids). Ids are kept after their target is
    deleted so the management page can show them as stale.
    """

    __tablename__ = "t_ai_gateway_keys"
    __table_args__ = (
        sa.CheckConstraint("status IN ('active', 'disabled', 'revoked')", name="ck_gateway_keys_status"),
        sa.CheckConstraint(
            "(rpm_limit IS NULL OR rpm_limit > 0) AND (tpm_limit IS NULL OR tpm_limit > 0) AND (max_parallel_requests IS NULL OR max_parallel_requests > 0)", name="ck_gateway_keys_limits"
        ),
        sa.CheckConstraint("ipm_limit IS NULL OR ipm_limit > 0", name="ck_gateway_keys_ipm"),
        sa.Index("uq_gateway_keys_tenant_name_live", "tenant_id", "name", unique=True, postgresql_where=text("status <> 'revoked'")),
        sa.Index("uq_gateway_keys_import_source", "import_source", "import_id", unique=True, postgresql_where=text("import_source IS NOT NULL")),
        {"schema": "usr_ai"},
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    tags: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    secret_hash: Mapped[str] = mapped_column(sa.CHAR(64), nullable=False)
    # Immutable provenance. Rotation and revocation still use the ordinary secret and status checks.
    import_source: Mapped[str | None] = mapped_column(String(128), nullable=True)
    import_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    import_digest: Mapped[str | None] = mapped_column(sa.CHAR(64), nullable=True)
    import_spec_hash: Mapped[str | None] = mapped_column(sa.CHAR(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active", server_default="active")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    allow_all_models: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=sa.false())
    allowed_model_ids: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    allowed_instance_ids: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    # NULL means unlimited.
    rpm_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tpm_limit: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    max_parallel_requests: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ipm_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # A day may also hold an image_usd budget alongside these quotas:
    # [{"window": "5h" | "day" | "week" | "month", "unit": "tokens" | "usd", "limit": n}].
    quotas: Mapped[list[Any]] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    # When the rolling window of each kind last opened ({"5h": ISO instant}); written by the data plane.
    quota_windows: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # After a rotation the secret it replaced keeps working until the grace period ends.
    previous_secret_hash: Mapped[str | None] = mapped_column(sa.CHAR(64), nullable=True)
    previous_secret_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str] = mapped_column(String(32), nullable=False)
    updated_by: Mapped[str | None] = mapped_column(String(32), nullable=True)


class GatewayImportedCredential(Base):
    """Exact wire spelling reserved for one imported key, even after revocation."""

    __tablename__ = "t_ai_gateway_imported_credentials"
    __table_args__ = {"schema": "usr_ai"}

    digest: Mapped[str] = mapped_column(sa.CHAR(64), primary_key=True)
    key_id: Mapped[str] = mapped_column(sa.ForeignKey("usr_ai.t_ai_gateway_keys.id", ondelete="CASCADE"), nullable=False)
    allow_raw_authorization: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=sa.false())


class GatewayRequestLog(BaseModel):
    """One row per model gateway call, written after the call ends.

    Request and response bodies are never stored. Token counts are NULL when
    the upstream did not report usage; NULL is not zero. ``key_name`` and
    ``tags`` are snapshots, so renaming a key does not rewrite history.
    """

    __tablename__ = "t_ai_gateway_request_logs"
    __table_args__ = (
        sa.CheckConstraint("usage_source IN ('reported', 'estimated', 'unavailable')", name="ck_gateway_request_logs_usage_source"),
        sa.Index("ix_gateway_request_logs_tenant_started", "tenant_id", "started_at"),
        sa.Index("ix_gateway_request_logs_key_started", "key_id", "started_at"),
        sa.Index("ix_gateway_request_logs_model_started", "gateway_model_id", "started_at"),
        # Retention deletes the oldest rows of every tenant.
        sa.Index("ix_gateway_request_logs_started", "started_at"),
        # The calls of one client session, in order.
        sa.Index("ix_gateway_request_logs_session_started", "session_id", "started_at", postgresql_where=sa.text("session_id IS NOT NULL")),
        {"schema": "usr_ai"},
    )

    # Append-heavy table: the four inherited timestamp columns keep their names
    # but drop their single-column indexes; queries use the started_at indexes.
    create_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=get_utc_now)
    update_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=get_utc_now)
    create_time: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=get_timestamp_ms)
    update_time: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=get_timestamp_ms)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    key_id: Mapped[str] = mapped_column(String(32), nullable=False)
    key_name: Mapped[str] = mapped_column(String(128), nullable=False)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Published-model id of calls made before the catalog replaced publishing; NULL since.
    gateway_model_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    upstream_model_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    upstream_model_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    endpoint: Mapped[str] = mapped_column(String(32), nullable=False)
    stream: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=sa.false())
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    error_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    prompt_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Prompt tokens served from the upstream's cache; they are part of ``prompt_tokens``.
    cache_read_input_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # USD at the price in force when the call ended; NULL when the model has no price or the usage is unknown.
    cost: Mapped[Decimal | None] = mapped_column(sa.Numeric(20, 10), nullable=True)
    # Round from the original price, before cost is stored at ten decimal places.
    # NUMERIC also covers the top of the USD column's range in billionths.
    budget_nano_usd: Mapped[Decimal | None] = mapped_column(sa.Numeric(20, 0), nullable=True)
    usage_details: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # Every upstream call the request made, in order, when it made more than one.
    attempts: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB, nullable=True)
    usage_source: Mapped[str] = mapped_column(String(16), nullable=False, default="unavailable", server_default="unavailable")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    first_token_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    end_user: Mapped[str | None] = mapped_column(String(255), nullable=True)
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tags: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # What made the call, as its User-Agent names it, and the session it says the call belongs to.
    client: Mapped[str | None] = mapped_column(String(64), nullable=True)
    client_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


class GatewayModelHealth(BaseModel):
    """The latest background health check of one registered model.

    One row per model, replaced by every check; there is no history. Written
    by the data plane, read by the management page.
    """

    __tablename__ = "t_ai_gateway_model_health"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "model_id", name="uq_gateway_model_health_tenant_model"),
        sa.CheckConstraint("status IN ('healthy', 'rate_limited', 'unhealthy')", name="ck_gateway_model_health_status"),
        {"schema": "usr_ai"},
    )

    create_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=get_utc_now)
    update_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=get_utc_now)
    create_time: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=get_timestamp_ms)
    update_time: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=get_timestamp_ms)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    model_id: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    # The upstream's answer; NULL when it could not be reached or did not answer in time.
    status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    response_time_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Why it is not healthy: rate_limit, credential, quota, model_gone, transient, timeout, unreachable.
    failure_class: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # A probe, or real calls that succeeded since the last round ("traffic").
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="probe", server_default="probe")


class GatewayDailyUsage(BaseModel):
    """Model gateway usage per UTC day, key, model and endpoint.

    Every request log adds to one row here in the same transaction, so sums
    over days do not scan the logs and outlive their retention. The measure
    columns carry the names of LiteLLM's daily spend tables. ``model_id`` is
    the registered model that served the calls, or ``''`` for calls refused
    before one was resolved; names are the latest snapshot.
    """

    __tablename__ = "t_ai_gateway_daily_usage"
    __table_args__ = (
        sa.UniqueConstraint("tenant_id", "date", "key_id", "model_id", "endpoint", name="uq_gateway_daily_usage_bucket"),
        sa.Index("ix_gateway_daily_usage_key_date", "key_id", "date"),
        {"schema": "usr_ai"},
    )

    create_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=get_utc_now)
    update_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=get_utc_now)
    create_time: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=get_timestamp_ms)
    update_time: Mapped[int | None] = mapped_column(BigInteger, nullable=True, default=get_timestamp_ms)

    id: Mapped[str] = mapped_column(String(32), primary_key=True, index=False, nullable=False)
    tenant_id: Mapped[str] = mapped_column(String(32), nullable=False)
    date: Mapped[calendar_date] = mapped_column(sa.Date, nullable=False)
    key_id: Mapped[str] = mapped_column(String(32), nullable=False)
    key_name: Mapped[str] = mapped_column(String(128), nullable=False)
    model_id: Mapped[str] = mapped_column(String(32), nullable=False, default="", server_default="")
    model_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    endpoint: Mapped[str] = mapped_column(String(32), nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    completion_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    cache_read_input_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    total_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    spend: Mapped[Decimal] = mapped_column(sa.Numeric(20, 10), nullable=False, default=0, server_default="0")
    # Sum of per-call budget debits, retained after the request logs expire.
    budget_nano_usd: Mapped[Decimal] = mapped_column(sa.Numeric(20, 0), nullable=False, default=0, server_default="0")
    image_spend: Mapped[Decimal] = mapped_column(sa.Numeric(20, 10), nullable=False, default=0, server_default="0")
    api_requests: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    successful_requests: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    failed_requests: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    # Calls whose usage is unknown and therefore missing from the token sums.
    usage_unknown_requests: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    total_response_time_ms: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")


def ensure_skill_deferred_constraints(bind: Any) -> None:
    """Install the two circular references after single-table bootstrap has finished."""
    for model in (SkillSpace, Skill):
        present = {fk["name"] for fk in sa.inspect(bind).get_foreign_keys(model.__tablename__, schema="usr_ai")}
        for constraint in model.__table__.foreign_key_constraints:
            if constraint.use_alter and constraint.name not in present:
                bind.execute(sa.schema.AddConstraint(constraint))


def models_in_fk_creation_order() -> list[type[Base]]:
    """按外键拓扑序返回全部映射模型类——父表一定排在引用它的子表之前。

    `init_database_tables` 是逐张 `Table.create()` 建表，而 `inspect.getmembers`
    只按**类名字母序**返回，两者叠加会在真实外键上炸掉：ChannelBinding /
    ChannelSecret / ChannelRuntimeStatus 都 `ForeignKey` 引用 ChatChannel，
    而字母序上 "Chann..." < "Chat..."（n < t），父表反而排在三个子表之后——
    空库首次初始化时三张子表全部 `UndefinedTable` 失败。这条路径只在**空库**
    首启时才真正建表，已有库全部走 skip，所以本地长期不暴露，CI 每次都是新库
    则必然复现。

    `metadata.sorted_tables` 是 SQLAlchemy 依据外键算出的拓扑序，用它排序即可
    一次修好，也自动覆盖以后任何新增的带外键模型。
    """
    models = [mapper.class_ for mapper in Base.registry.mappers]
    creation_order = {table: index for index, table in enumerate(Base.metadata.sorted_tables)}
    # 未映射到具体 Table 的（抽象基类等）排到末尾，保持原有的宽松行为
    return sorted(models, key=lambda model: creation_order.get(getattr(model, "__table__", None), len(creation_order)))


def ensure_model_indexes(connection: sa.Connection, metadata: sa.MetaData) -> None:
    """Reconcile ordinary and unique B-tree indexes in the migration owner only."""
    schema = "usr_ai"
    inspector = sa_inspect(connection)
    existing = inspector.get_multi_indexes(schema=schema)
    for table in metadata.tables.values():
        if table.schema != schema or (schema, table.name) not in existing:
            continue
        # A partial/expression index cannot cover an unconditional declaration.
        # Leave their definitions to the migrations that own their predicates.
        covered: dict[tuple[str, ...], bool] = {}
        by_name = set()
        for actual in existing[schema, table.name]:
            by_name.add(actual["name"])
            options = actual.get("dialect_options", {})
            if options.get("postgresql_where") or options.get("postgresql_using", "btree") != "btree" or None in actual["column_names"]:
                continue
            columns = tuple(str(column) for column in actual["column_names"])
            covered[columns] = covered.get(columns, False) or bool(actual["unique"])
        for index in sorted(table.indexes, key=lambda idx: (not idx.unique, str(idx.name))):
            if index.dialect_options["postgresql"].get("where") is not None or not all(isinstance(expr, sa.Column) for expr in index.expressions):
                continue
            columns = tuple(column.name for column in index.columns)
            if columns in covered and (covered[columns] or not index.unique):
                continue
            name = connection.dialect.identifier_preparer.format_index(index)
            if name in by_name:
                raise RuntimeError(f"Conflicting index {name} on {table.fullname}")
            index.create(connection)
            covered[columns] = index.unique
            logging.info("Created missing index %s on %s", name, table.fullname)


def init_database_tables() -> str:
    # 需要检查的 schema 名称
    schema_name = "usr_ai"

    # 检查 schema 是否存在
    schema_exists = False
    try:
        with engine.connect() as connection:
            result = connection.execute(text("SELECT schema_name FROM information_schema.schemata WHERE schema_name = :schema_name"), {"schema_name": schema_name})
            schema_exists = result.fetchone() is not None

        # 如果 schema 不存在，则返回报错提示
        if not schema_exists:
            error_msg = f"Schema {schema_name} does not exist. Please ensure the schema is created before proceeding."
            logging.error(error_msg)
            raise RuntimeError(error_msg)
        else:
            logging.info(f"Schema {schema_name} already exists. Continuing with table creation...")

    except OperationalError as e:
        logging.exception(f"OperationalError while checking schema existence: {e}")
        raise RuntimeError("Failed to inspect database schema") from e

    # 获取现有表列表
    inspector = sa_inspect(engine)
    existing_tables = set(inspector.get_table_names(schema=schema_name))  # 使用 set 提高查找效率
    table_objs = []
    create_failed_list = []

    # 外键拓扑序，不是类名字母序——理由见 models_in_fk_creation_order 的 docstring
    for obj in models_in_fk_creation_order():
        table_objs.append(obj)
        table_name = obj.__tablename__

        # 检查表是否存在
        if table_name not in existing_tables:
            logging.info(f"Table {table_name} does not exist, creating...")
            try:
                # 使用更安全的方式创建表
                # checkfirst=True 确保 SQLAlchemy 再次检查表是否存在
                obj.__table__.create(bind=engine, checkfirst=True)
                logging.info(f"Successfully created table: {table_name}")

                # 更新已存在的表列表，避免后续重复检查
                existing_tables.add(table_name)

            except OperationalError as e:
                logging.exception(f"Error creating table {table_name}: {e}")
                create_failed_list.append(table_name)
            except Exception as e:
                # 捕获其他可能的异常
                logging.exception(f"Unexpected error creating table {table_name}: {e}")
                create_failed_list.append(table_name)
        else:
            logging.debug(f"Table {table_name} already exists, skipping creation")

    if create_failed_list:
        error_msg = f"Failed to create tables: {create_failed_list}"
        logging.error(error_msg)
        raise Exception(error_msg)

    with engine.begin() as skill_connection:
        ensure_skill_deferred_constraints(skill_connection)
        ensure_model_indexes(skill_connection, Base.metadata)

    logging.info("Database table initialization completed successfully")
    return "Success"


def upgrade_database_tables(is_fresh_install: bool = False) -> str:
    logging.info("开始执行数据库结构升级...")

    # 获取项目根目录
    # 注意：此处假设db_models.py位于api/db目录下，根据实际项目结构调整
    current_dir = os.path.dirname(os.path.abspath(__file__))
    base_dir = os.path.abspath(os.path.join(current_dir, "..", ".."))

    # Alembic配置文件路径
    alembic_ini_path = os.path.join(base_dir, "alembic.ini")
    alembic_path = os.path.join(base_dir, "configs", "alembic")

    if not os.path.exists(alembic_ini_path):
        error_msg = f"Alembic配置文件不存在: {alembic_ini_path}"
        logging.error(error_msg)
        raise FileNotFoundError(error_msg)

    try:
        # 创建Alembic配置对象
        alembic_cfg = Config(alembic_ini_path)

        # 仅设置迁移脚本路径。数据库连接通过 attributes 传递，避免 URL 中 `%` 被 ConfigParser 插值解析。
        alembic_cfg.set_main_option("script_location", alembic_path)
        # 获取数据库连接
        # 使用 engine.begin() 确保迁移事务在成功后提交，
        # 避免连接归还时被连接池回滚钩子撤销。
        with engine.begin() as connection:
            alembic_cfg.attributes["connection"] = connection
            # 检查schema是否存在
            schema_name = "usr_ai"

            # 获取当前数据库版本
            context = MigrationContext.configure(connection, opts={"version_table_schema": schema_name})
            current_revisions = context.get_current_heads()

            # 获取最新迁移版本
            script_directory = ScriptDirectory.from_config(alembic_cfg)
            head_rev = script_directory.get_current_head()
            target_revisions = (head_rev,) if head_rev is not None else ()

            if current_revisions == target_revisions:
                logging.info(f"数据库已经是最新版本: {head_rev}")
                return "数据库已经是最新版本"

            logging.info(f"当前数据库版本: {', '.join(current_revisions) or '无版本'}")
            logging.info(f"目标数据库版本: {head_rev or '无版本'}")

            # 全新环境：表刚由 init_web_db() 按最新 db_models.py 创建，
            # 无需跑历史迁移（历史迁移只针对老环境做列/重命名补丁），
            # 直接 stamp 到 head 即可。
            if not current_revisions and is_fresh_install:
                logging.info("检测到全新环境，跳过历史迁移，直接 stamp 到最新版本...")
                command.stamp(alembic_cfg, "head")
                logging.info(f"全新环境已 stamp 到最新版本: {head_rev}")
                return "全新环境已 stamp 最新版本"

            # 存量环境（含迁移体系建立之前的老环境）：正常升级
            logging.info("开始执行数据库迁移...")
            command.upgrade(alembic_cfg, "head")

            logging.info("数据库迁移成功完成")
            return "数据库迁移成功完成"

    except Exception as e:
        error_msg = f"数据库迁移过程中发生错误: {e!s}"
        logging.error(error_msg)
        import traceback

        logging.error(traceback.format_exc())
        raise RuntimeError(error_msg) from e


def with_retry(max_retries=3, retry_delay=1.0):
    """为数据库操作添加重试机制

    Args:
        max_retries (int): 最大重试次数
        retry_delay (float): 初始重试延迟(秒)，将指数增长

    Returns:
        装饰后的函数
    """

    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            last_exception = None
            for retry in range(max_retries):
                try:
                    return func(*args, **kwargs)
                except Exception as e:
                    last_exception = e
                    # 获取self和方法名用于日志记录
                    self_obj = args[0] if args else None
                    func_name = func.__name__
                    lock_name = getattr(self_obj, "lock_name", "unknown") if self_obj else "unknown"

                    if retry < max_retries - 1:
                        current_delay = retry_delay * (2**retry)
                        logging.warning(f"{func_name} {lock_name} 失败: {e!s}, 重试中 ({retry + 1}/{max_retries})")
                        time.sleep(current_delay)
                    else:
                        logging.error(f"{func_name} {lock_name} 在所有尝试后失败: {e!s}")

            if last_exception:
                raise last_exception
            return False

        return wrapper

    return decorator


# Extension tables share this metadata without expanding the legacy model file.
# Importing the module (rather than its classes) also permits its Base import.
from api.db import memory_compaction_models as _memory_compaction_models  # noqa: F401
from api.db import memory_execution_models as _memory_execution_models  # noqa: F401
from api.db import memory_incremental_models as _memory_incremental_models  # noqa: F401
from api.db import memory_maintenance_models as _memory_maintenance_models  # noqa: F401
from api.db import memory_revision_models as _memory_revision_models  # noqa: F401
from api.db import memory_verification_models as _memory_verification_models  # noqa: F401
from api.db import memory_writer_models as _memory_writer_models  # noqa: F401
from api.db import run_models as _run_models  # noqa: F401


class PostgreSQLDatabaseLock:
    """PostgreSQL 数据库锁实现"""

    def __init__(self, session: Session, lock_name: str, timeout: int = 10):
        """初始化 PostgreSQL 锁

        Args:
            session: SQLAlchemy 会话对象
            lock_name: 锁名称
            timeout: 获取锁的超时时间(秒)
        """
        self.session = session
        self.lock_name = lock_name
        self.lock_id = int(hashlib.md5(lock_name.encode()).hexdigest(), 16) % (2**31 - 1)
        self.timeout = int(timeout)

    @with_retry(max_retries=3, retry_delay=1.0)
    def lock(self):
        """获取锁

        Returns:
            bool: 成功时返回 True

        Raises:
            Exception: 获取锁失败时抛出异常
        """
        result = self.session.execute(text("SELECT pg_try_advisory_lock(:lock_id)"), {"lock_id": self.lock_id})
        row = result.fetchone()

        if not row or row[0] == 0:
            raise Exception(f"获取 PostgreSQL 锁 {self.lock_name} 超时")
        elif row[0] == 1:
            return True
        else:
            raise Exception(f"获取锁 {self.lock_name} 失败")

    @with_retry(max_retries=3, retry_delay=1.0)
    def unlock(self):
        """释放锁

        Returns:
            bool: 成功时返回 True

        Raises:
            Exception: 释放锁失败时抛出异常
        """
        result = self.session.execute(text("SELECT pg_advisory_unlock(:lock_id)"), {"lock_id": self.lock_id})
        row = result.fetchone()

        if not row or row[0] == 0:
            raise Exception(f"PostgreSQL 锁 {self.lock_name} 不是由当前会话持有")
        elif row[0] == 1:
            return True
        else:
            raise Exception(f"PostgreSQL 锁 {self.lock_name} 不存在")

    def __enter__(self):
        """上下文管理器入口"""
        self.lock()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """上下文管理器退出"""
        self.unlock()

    def __call__(self, func):
        """使类实例可作为装饰器使用"""

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            with self:
                return func(*args, **kwargs)

        return wrapper


class MySQLDatabaseLock:
    """MySQL 数据库锁实现"""

    def __init__(self, session: Session, lock_name: str, timeout: int = 10):
        """初始化 MySQL 锁

        Args:
            session: SQLAlchemy 会话对象
            lock_name: 锁名称
            timeout: 获取锁的超时时间(秒)
        """
        self.session = session
        self.lock_name = lock_name
        self.timeout = int(timeout)

    @with_retry(max_retries=3, retry_delay=1.0)
    def lock(self):
        """获取锁

        Returns:
            bool: 成功时返回 True

        Raises:
            Exception: 获取锁失败时抛出异常
        """
        result = self.session.execute(text("SELECT GET_LOCK(:lock_name, :timeout)"), {"lock_name": self.lock_name, "timeout": self.timeout})
        row = result.fetchone()

        if not row or row[0] is None:
            raise Exception(f"获取 MySQL 锁 {self.lock_name} 出错")
        elif row[0] == 0:
            raise Exception(f"获取 MySQL 锁 {self.lock_name} 超时")
        elif row[0] == 1:
            return True
        else:
            raise Exception(f"获取锁 {self.lock_name} 失败")

    @with_retry(max_retries=3, retry_delay=1.0)
    def unlock(self):
        """释放锁

        Returns:
            bool: 成功时返回 True

        Raises:
            Exception: 释放锁失败时抛出异常
        """
        result = self.session.execute(text("SELECT RELEASE_LOCK(:lock_name)"), {"lock_name": self.lock_name})
        row = result.fetchone()

        if not row or row[0] is None:
            raise Exception(f"释放 MySQL 锁 {self.lock_name} 出错")
        elif row[0] == 0:
            raise Exception(f"MySQL 锁 {self.lock_name} 不是由当前会话持有")
        elif row[0] == 1:
            return True
        else:
            raise Exception(f"MySQL 锁 {self.lock_name} 不存在")

    def __enter__(self):
        """上下文管理器入口"""
        self.lock()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """上下文管理器退出"""
        self.unlock()

    def __call__(self, func):
        """使类实例可作为装饰器使用"""

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            with self:
                return func(*args, **kwargs)

        return wrapper


class SQLiteDatabaseLock:
    """SQLite 数据库锁实现 (使用表锁模拟)"""

    def __init__(self, session: Session, lock_name: str, timeout: int = 10):
        """初始化 SQLite 锁

        Args:
            session: SQLAlchemy 会话对象
            lock_name: 锁名称
            timeout: 获取锁的超时时间(秒)
        """
        self.session = session
        self.lock_name = lock_name
        self.timeout = int(timeout)
        self._ensure_lock_table()

    def _ensure_lock_table(self):
        """确保锁表存在"""
        try:
            self.session.execute(
                text("""
                                      CREATE TABLE IF NOT EXISTS advisory_locks
                                      (
                                          lock_name
                                          TEXT
                                          PRIMARY
                                          KEY,
                                          session_id
                                          TEXT,
                                          created_at
                                          TIMESTAMP
                                          DEFAULT
                                          CURRENT_TIMESTAMP
                                      )
                                      """)
            )
            self.session.commit()
        except SQLAlchemyError:
            self.session.rollback()
            # 如果表已存在，忽略错误

    @with_retry(max_retries=3, retry_delay=1.0)
    def lock(self):
        """获取锁"""
        session_id = str(id(self.session))
        start_time = time.time()

        while time.time() - start_time < self.timeout:
            try:
                self.session.execute(text("INSERT INTO advisory_locks (lock_name, session_id) VALUES (:lock_name, :session_id)"), {"lock_name": self.lock_name, "session_id": session_id})
                self.session.commit()
                return True
            except SQLAlchemyError:
                # 锁已被获取，回滚并等待重试
                self.session.rollback()
                time.sleep(0.5)

        raise Exception(f"获取 SQLite 锁 {self.lock_name} 超时")

    @with_retry(max_retries=3, retry_delay=1.0)
    def unlock(self):
        """释放锁"""
        session_id = str(id(self.session))
        try:
            result = self.session.execute(text("DELETE FROM advisory_locks WHERE lock_name = :lock_name AND session_id = :session_id"), {"lock_name": self.lock_name, "session_id": session_id})
            self.session.commit()

            if result.rowcount == 0:
                # 没有删除任何行，说明锁不是由当前会话持有
                raise Exception(f"SQLite 锁 {self.lock_name} 不是由当前会话持有")

            return True
        except SQLAlchemyError as e:
            self.session.rollback()
            raise Exception(f"释放 SQLite 锁失败: {e!s}")

    def __enter__(self):
        """上下文管理器入口"""
        self.lock()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """上下文管理器退出"""
        self.unlock()

    def __call__(self, func):
        """使类实例可作为装饰器使用"""

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            with self:
                return func(*args, **kwargs)

        return wrapper


class DatabaseLock:
    """数据库锁工厂类，根据数据库类型创建合适的锁实现"""

    @staticmethod
    def create(session: Session, lock_name: str, timeout: int = 10, db_type: str = None):
        """创建合适的数据库锁实例

        Args:
            session: SQLAlchemy 会话对象
            lock_name: 锁名称
            timeout: 获取锁超时时间(秒)
            db_type: 数据库类型 ('postgresql', 'mysql', 'sqlite' 或 None 自动检测)

        Returns:
            对应数据库类型的锁对象
        """
        if db_type is None:
            # 自动检测数据库类型
            db_type = session.bind.dialect.name.lower()

        if db_type.lower() == "postgresql":
            return PostgreSQLDatabaseLock(session, lock_name, timeout)
        elif db_type.lower() in ("mysql", "oceanbase"):
            # OceanBase 兼容 MySQL 协议，使用相同的锁实现
            return MySQLDatabaseLock(session, lock_name, timeout)
        elif db_type.lower() == "sqlite":
            return SQLiteDatabaseLock(session, lock_name, timeout)
        else:
            # 对于其他数据库类型，使用 SQLite 的模拟实现
            logging.warning(f"未知数据库类型 {db_type}，使用基于表的锁实现")
            return SQLiteDatabaseLock(session, lock_name, timeout)


# 辅助函数 - 创建任务锁名称
def task_lock_name(task_id: str, operation: str = "update") -> str:
    """为任务生成锁名称

    Args:
        task_id: 任务ID
        operation: 操作类型

    Returns:
        格式化的锁名称
    """
    return f"{operation}_task_{task_id}"


# 装饰器工厂函数 - 创建用于保护函数的锁装饰器
def with_advisory_lock(lock_name_template: str, timeout: int = 10):
    """创建一个数据库锁装饰器

    Args:
        lock_name_template: 锁名称模板，使用 {} 作为参数占位符
        timeout: 获取锁的超时时间(秒)

    Returns:
        装饰器函数

    示例:
        @with_advisory_lock("update_progress_{}")
        def update_progress(db: Session, task_id: str, info: dict):
            # 函数内容...
    """

    def decorator(func):
        @functools.wraps(func)
        def wrapper(db: Session, id: str, *args, **kwargs):
            # 格式化锁名称
            lock_name = lock_name_template.format(id)

            # 创建并使用锁
            with DatabaseLock.create(db, lock_name, timeout):
                return func(db, id, *args, **kwargs)

        return wrapper

    return decorator
