import asyncio
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from sqlalchemy import delete, literal, select
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.orm import Session

from api.db import UserTenantRole
from api.db.db_models import LLM, CanvasTemplate, GuardDimension, LLMFactories, db_connection
from api.db.joint_services.memory_message_service import fix_missing_tokenized_memory, init_memory_size_cache, init_message_id_sequence
from api.db.joint_services.tenant_model_service import get_model_config_by_type_and_name
from api.db.model_contract import ModelRegistration
from api.db.schema_bootstrap import bootstrap_database_schema
from api.db.services import UserService
from api.db.services.document_service import DocumentService
from api.db.services.knowledgebase_service import KnowledgebaseService
from api.db.services.provider_verification import verify_model
from api.db.services.system_settings_service import SystemSettingsService
from api.db.services.tenant_llm_service import TenantLLMService
from api.db.services.user_service import TenantService
from api.db.template_utils import normalize_canvas_template_categories

# from api.common.base64 import encode_to_base64
from common import settings
from common.constants import LLMType
from common.file_utils import get_project_base_directory
from common.misc_utils import get_uuid
from scripts.init_ai_guard_system import init_ai_guard_system

# 超级用户默认配置（支持环境变量覆盖）
DEFAULT_SUPERUSER_NICKNAME = os.getenv("DEFAULT_SUPERUSER_NICKNAME", "admin")
DEFAULT_SUPERUSER_EMAIL = os.getenv("DEFAULT_SUPERUSER_EMAIL", "admin@datav.com")
DEFAULT_SUPERUSER_PASSWORD = os.getenv("DEFAULT_SUPERUSER_PASSWORD", "admin")

# The API does not listen yet while the default models are tried.
MODEL_PROBE_SECONDS = 10.0


def report_default_models(configs: dict[LLMType, dict[str, Any]]) -> None:
    """Log the default models that do not answer. They never stop startup, and together hold it no longer than the limit."""
    answered: set[LLMType] = set()

    def probe(kind: LLMType, config: dict[str, Any]) -> None:
        try:
            declaration = ModelRegistration(model_name=config["llm_name"], model_types=[kind.value], max_tokens=config.get("max_tokens") or 0)
            asyncio.run(verify_model(config["llm_factory"], config.get("api_key") or "", config.get("api_base") or "", declaration))
            answered.add(kind)
        except Exception as error:
            # verify_model has logged the reason. Its text is safe, others may quote the settings.
            logging.debug("Default model probe ended with %s", type(error).__name__)

    # A blocking SDK call cannot be cancelled, only left behind.
    workers = {kind: threading.Thread(target=probe, args=(kind, config), name=f"default-{kind.value}-probe", daemon=True) for kind, config in configs.items()}
    deadline = time.monotonic() + MODEL_PROBE_SECONDS
    for worker in workers.values():
        worker.start()
    for kind, worker in workers.items():
        worker.join(max(0.0, deadline - time.monotonic()))
        if worker.is_alive():
            logging.error("Default %s model did not answer within %g seconds; starting without it", kind.value, MODEL_PROBE_SECONDS)
        elif kind not in answered:
            logging.error("Default %s model failed its startup check", kind.value)


def init_superuser(
    db: Session, nickname: str = DEFAULT_SUPERUSER_NICKNAME, email: str = DEFAULT_SUPERUSER_EMAIL, password: str = DEFAULT_SUPERUSER_PASSWORD, role: UserTenantRole = UserTenantRole.OWNER
) -> None:
    """
    初始化超级用户

    Args:
        db: 数据库会话
        nickname: 用户昵称，默认从环境变量 DEFAULT_SUPERUSER_NICKNAME 读取
        email: 用户邮箱，默认从环境变量 DEFAULT_SUPERUSER_EMAIL 读取
        password: 用户密码，默认从环境变量 DEFAULT_SUPERUSER_PASSWORD 读取
        role: 用户角色，默认为 OWNER
    """
    # 检查是否已存在该邮箱的用户
    existing_admin = UserService.query_user_onlywith_email(db, email)
    if existing_admin:
        logging.info(f"超级用户已存在（邮箱：{email}），跳过初始化")
        return

    user_info = {
        "id": get_uuid(),
        "password": password,
        "nickname": nickname,
        "is_superuser": True,
        "email": email,
        "status": "1",
    }
    from api.db.joint_services.user_account_service import initialize_user_tenant

    try:
        UserService.save(db, commit=False, **user_info)
        tenant_object = initialize_user_tenant(db, user_info, role)
        tenant = tenant_object.to_dict()
        db.commit()
    except Exception:
        db.rollback()
        raise

    logging.info(f"Super user initialized. email: {email},A default password has been set; changing the password after login is strongly recommended.")

    defaults = {LLMType.CHAT: tenant["llm_id"], LLMType.EMBEDDING: tenant["embd_id"]}
    report_default_models({kind: get_model_config_by_type_and_name(db, tenant["tenant_id"], kind.value, name) for kind, name in defaults.items() if name})


def init_llm_factory(db: Session) -> None:
    from api.db.services.model_provider_service import catalog

    # The modern catalog is authoritative. The legacy table keeps a primary
    # capability and IMAGE2TEXT tag for the active admin read projection.
    with db.begin_nested():
        db.execute(delete(LLMFactories))
        db.execute(delete(LLM))
        factory_fields = set(LLMFactories.__table__.columns.keys())
        for factory in settings.FACTORY_LLM_INFOS:
            db.add(LLMFactories(**{key: value for key, value in factory.items() if key in factory_fields}))
            for model in catalog(factory["name"]):
                raw = next(item for item in factory["llm"] if item["llm_name"] == model.model_name)
                tags = list(dict.fromkeys(tag.strip() for tag in raw.get("tags", "").split(",") if tag.strip()))
                if "image2text" in model.model_types and "IMAGE2TEXT" not in tags:
                    tags.append("IMAGE2TEXT")
                db.add(LLM(fid=factory["name"], llm_name=model.model_name, mdl_type=model.model_types[0], max_tokens=model.max_tokens, tags=",".join(tags), is_tools=model.is_tools))
        db.flush()
    db.commit()


def update_document_number_in_init(db: Session) -> None:
    doc_count = DocumentService.get_all_kb_doc_count(db)
    for kb_id in KnowledgebaseService.get_all_ids(db):
        KnowledgebaseService.update_document_number_in_init(db, kb_id=kb_id, doc_num=doc_count.get(kb_id, 0))


def _read_graph_templates(directory: str) -> list[dict[str, Any]]:
    """Validate the whole catalogue before writing any of its IDs."""
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for filename in sorted(os.listdir(directory)):
        if not filename.endswith(".json"):
            continue
        with open(os.path.join(directory, filename), encoding="utf-8") as source:
            row = normalize_canvas_template_categories(json.load(source))
        key = row.get("id")
        if type(key) not in (int, str) or not str(key).strip() or len(str(key)) > 32 or str(key) in seen:
            raise ValueError(f"Invalid or duplicate template ID in {filename}")
        if not isinstance(row.get("dsl"), dict) or not isinstance(row.get("title"), dict):
            raise ValueError(f"Invalid canvas template in {filename}")
        seen.add(str(key))
        row["id"] = str(key)
        row.setdefault("avatar", None)
        row.setdefault("description", None)
        row["canvas_category"] = row.get("canvas_category") or "agent_canvas"
        rows.append(row)
    return rows


def _retired_templates(directory: str) -> list[dict[str, Any]]:
    """Only retire historical built-ins with their original identity."""
    path = Path(directory).parent / "retired_templates.json"
    if not path.is_file():
        return []
    entries = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(entries, list):
        raise ValueError("Invalid retired template list")
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Invalid retired template")
        key, title, category = entry.get("id"), entry.get("title"), entry.get("canvas_category")
        if not isinstance(key, str) or not 0 < len(key) <= 32 or not isinstance(category, str) or not category:
            raise ValueError("Invalid retired template identity")
        if not isinstance(title, str | dict) or not title:
            raise ValueError("Invalid retired template title")
    return entries


def add_graph_templates(db: Session) -> None:
    directory = os.path.join(get_project_base_directory(), "agent", "templates")
    if not os.path.isdir(directory):
        logging.warning("Missing agent templates!")
        return
    rows = _read_graph_templates(directory)
    if not rows:
        return

    # Never infer ownership of a local installation from missing files.
    retired = _retired_templates(directory)
    current = {row["id"] for row in rows}
    statement = insert(CanvasTemplate).values(rows)
    fields = ("avatar", "title", "description", "canvas_type", "canvas_types", "canvas_category", "dsl", "update_time", "update_date")
    db.execute(statement.on_conflict_do_update(index_elements=[CanvasTemplate.id], set_={field: statement.excluded[field] for field in fields}))
    for entry in retired:
        if entry["id"] not in current:
            db.execute(
                delete(CanvasTemplate).where(
                    CanvasTemplate.id == entry["id"],
                    CanvasTemplate.canvas_category == entry["canvas_category"],
                    CanvasTemplate.title == literal(entry["title"], type_=JSONB),
                )
            )
    db.commit()


def init_guard_system_wrapper(db: Session, tenant_id: str, user_id: str):
    """
    初始化AI安全护栏系统（仅在未初始化时执行）

    Args:
        db: 数据库会话
        tenant_id: 租户ID
        user_id: 用户ID
    """
    try:
        # 检查是否已有任何租户初始化过（由于code字段全局唯一，只能初始化一次）
        existing_dimensions = db.query(GuardDimension).count()

        if existing_dimensions > 0:
            logging.info(f"AI安全护栏系统已初始化（发现 {existing_dimensions} 个维度），跳过初始化")
            return

        logging.info(f"开始初始化AI安全护栏系统，租户: {tenant_id}, 用户: {user_id}")

        # 使用 init_ai_guard_system 进行初始化
        init_ai_guard_system(tenant_id=tenant_id, created_by=user_id)

        logging.info("✅ AI安全护栏系统初始化完成")

    except Exception as e:
        logging.error(f"初始化AI安全护栏系统失败: {e}")
        raise


def init_table(db: Session):
    """从 configs/system_settings.json 初始化系统设置（幂等）"""
    settings_file = os.path.join(get_project_base_directory(), "configs", "system_settings.json")
    if not os.path.exists(settings_file):
        logging.warning("Missing system_settings.json, skipping system settings initialization")
        return

    with open(settings_file, encoding="utf-8") as f:
        records_from_file = json.load(f)["system_settings"]

    # 获取已有记录，构建索引
    records_from_db = SystemSettingsService.get_all(db)
    existing_names = {record.name for record in records_from_db}

    # 筛选出需要新增的记录
    to_save = [record for record in records_from_file if record["name"] not in existing_names]

    if to_save:
        try:
            SystemSettingsService.insert_many(db, to_save, len(to_save))
            logging.info(f"Initialized {len(to_save)} system settings")
        except Exception as e:
            logging.exception(f"System settings init error: {e}")
            raise


def _init_web_data_with_db(db: Session) -> None:
    start_time = time.time()
    try:
        init_table(db)

        init_llm_factory(db)
        update_document_number_in_init(db)

        # 获取所有用户（只查询一次）
        all_users = UserService.get_all(db)

        # 如果没有用户，创建超级用户
        if len(all_users) == 0:
            # 额外检查：通过邮箱查询是否已经存在超级用户
            existing_admin = UserService.query_user_onlywith_email(db, DEFAULT_SUPERUSER_EMAIL)
            if not existing_admin:
                init_superuser(db)
                # 重新获取用户列表
                all_users = UserService.get_all(db)
            else:
                logging.info("超级用户已存在，跳过初始化")
                all_users = [existing_admin]

        for tenant_id in db.scalars(select(TenantService.model.id).order_by(TenantService.model.id)):
            TenantLLMService.ensure_ocr_models_from_env(db, tenant_id)
        db.commit()

        add_graph_templates(db)

        # 初始化AI安全护栏系统
        # 检查是否已有guard数据
        existing_guard_data = db.query(GuardDimension).count()
        if existing_guard_data == 0:
            # 未初始化，查找超级用户
            superuser = next((user for user in all_users if user.is_superuser), None)

            if superuser:
                logging.info(f"使用超级用户 {superuser.id} 初始化AI安全护栏系统")
                init_guard_system_wrapper(db, tenant_id=superuser.id, user_id=superuser.id)
            else:
                logging.warning("未找到超级用户，跳过AI安全护栏系统初始化")
        else:
            logging.info("AI安全护栏系统已存在数据，跳过初始化")

        # Initialize message ID sequence and memory size cache
        init_message_id_sequence(db)
        init_memory_size_cache(db)
        fix_missing_tokenized_memory(db)

        logging.info(f"init web data success:{time.time() - start_time}")
    except Exception:
        # 对外部传入的 db：这里 rollback 只负责清理当前函数内造成的脏事务状态
        # （具体 commit 发生在各 Service 内部）
        try:
            db.rollback()
        except Exception:
            pass
        raise


def init_web_data(db: Session | None = None):
    """
    初始化默认数据。

    为什么默认走 `db_connection()`：
    - 统一会话创建/异常回滚/关闭的逻辑
    - 避免 `SessionLocal()` 作为默认参数在 import 阶段就创建 Session（多进程部署会踩坑）
    - 仍支持外部传入 db（比如想复用同一个 session 做一串初始化）
    """
    if db is None:
        with db_connection() as _db:
            return _init_web_data_with_db(_db)
    return _init_web_data_with_db(db)


if __name__ == "__main__":
    bootstrap_database_schema(migrate=True)
    init_web_data()
