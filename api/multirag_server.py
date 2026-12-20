import os
import time

start_ts = time.time()

# LiteLLM otherwise fetches its model cost map during import. Set this before
# bootstrap and API imports so server startup does not require external access.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

from agent.plugin import GlobalPluginManager
from common.log_utils import init_root_logger

init_root_logger("multirag_server")

# 显式初始化：加载类型化配置（fail-fast）并创建资源（doc store/存储/检索器/SECRET_KEY）。
# 不再依赖"导入 api.apps 的副作用"这一隐式顺序（曾因 F401 清理导致启动崩溃）。
from common import bootstrap

bootstrap.ensure_initialized()

import faulthandler
import logging
import signal
import sys
import threading
import uuid

import uvicorn

# 承重导入，不可删除（F401 误报）：
# uvicorn.run("api.multirag_server:app", ...) 按字符串引用本模块的 app 属性。
# （api.apps 自身带幂等初始化守卫，与上方显式 bootstrap 双保险。）
from api.apps import app  # noqa: F401
from api.db.db_models import SessionLocal, db_connection
from api.db.init_data import init_superuser, init_web_data
from api.db.runtime_config import RuntimeConfig
from api.db.schema_bootstrap import bootstrap_database_schema
from api.db.services.document_service import DocumentService
from common import settings
from common.file_utils import get_project_base_directory

# from common.config_utils import show_configs
from common.mcp_tool_call_conn import shutdown_all_mcp_sessions
from common.versions import get_multirag_version
from core.utils.redis_conn import RedisDistributedLock

print("Start MultiRAG server...")

stop_event = threading.Event()

MultiRAG_DEBUGPY_LISTEN = int(os.environ.get("MultiRAG_DEBUGPY_LISTEN", "0"))


def update_progress():
    """
    定期更新文档服务进度
    """
    lock_value = str(uuid.uuid4())
    redis_lock = RedisDistributedLock("update_progress", lock_value=lock_value, timeout=60)
    logging.info(f"update_progress lock_value: {lock_value}")
    while not stop_event.is_set():
        db = None
        try:
            if redis_lock.acquire():
                db = SessionLocal()  # 创建数据库会话
                DocumentService.update_progress(db)  # 更新文档服务进度
                redis_lock.release()
        except Exception:
            logging.exception("update_progress exception")
        finally:
            # ⚠️ 关键修复：先关闭数据库连接，再等待
            # 这样连接可以立即归还到连接池，避免占用期间阻塞其他请求
            if db:
                try:
                    db.close()
                except Exception:
                    pass
            try:
                redis_lock.release()
            except Exception:
                pass
            # 等待下一次循环（此时连接已归还）
            stop_event.wait(6)


def signal_handler(sig, frame):
    logging.info("Received interrupt signal, shutting down...")
    shutdown_all_mcp_sessions()
    stop_event.set()
    stop_event.wait(1)  # 最多等待1秒，stop_event已设置则立即返回
    sys.exit(0)


if __name__ == "__main__":
    faulthandler.enable()
    # ============================================================================
    # 启动脚本 - 负责进程级别的初始化和服务器启动
    #
    # 职责划分：
    # - 此文件：进程启动时的一次性操作（数据库迁移、参数解析等）
    # - api/apps/__init__.py lifespan：应用运行时的初始化和资源管理
    # ============================================================================

    #     logging.info(r"""
    # ============================================================================
    #      __  ___            __   __     _             ____     ___       ______
    #     /  |/  /  __  __   / /  / /_   (_)           / __ \   /   |     / ____/
    #    / /|_/ /  / / / /  / /  / __/  / /  ______   / /_/ /  / /| |    / / __
    #   / /  / /  / /_/ /  / /  / /_   / /  /_____/  / _, _/  / ___ |   / /_/ /
    #  /_/  /_/   \__,_/  /_/   \__/  /_/           /_/ |_|  /_/  |_|   \____/
    #
    #                         ╔╦╗ ┬ ┬ ┬  ┌┬┐ ┬ ┬─┐ ┌─┐ ╔═╗
    #                         ║║║ │ │ │   │  │ ├┬┘ ├─┤ ║ ╦    【——v0.9.9——】
    #                         ╩ ╩ └─┘ ┴─┘ ┴  ┴ ┴└─ ┴ ┴ ╚═╝
    # ============================================================================
    #                 """)
    # 装饰性 banner 走 stdout：多行 ASCII art 进 JSON 日志会被压成一行 \n 串（不可读）
    print(r"""
============================================================================
                __  ___      ____  _ ____  ___   ______
               /  |/  /_  __/ / /_(_) __ \/   | / ____/
              / /|_/ / / / / / __/ / /_/ / /| |/ / __   v0.9.9
             / /  / / /_/ / / /_/ / _, _/ ___ / /_/ /
            /_/  /_/\__,_/_/\__/_/_/ |_/_/  |_\____/
============================================================================
                """)

    # ============ 版本和环境信息 ============
    logging.info(f"MultiRAG version: {get_multirag_version()}")
    logging.info(f"project base: {get_project_base_directory()}")

    # ============ 命令行参数解析 ============
    import argparse

    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--version", default=False, help="MultiRAG version", action="store_true")
    parser.add_argument("--debug", default=False, help="debug mode", action="store_true")
    parser.add_argument("--init-superuser", default=False, help="init superuser", action="store_true")
    parser.add_argument("--migrate", action="store_true", help="Create or upgrade the database schema before startup")
    args = parser.parse_args()

    if args.version:
        print(get_multirag_version())
        sys.exit(0)

    # ============ 运行时配置（需要在数据库初始化前设置）============
    RuntimeConfig.DEBUG = args.debug
    if RuntimeConfig.DEBUG:
        logging.info("Running in DEBUG mode")

    # ============ 开发调试配置 ============
    if MultiRAG_DEBUGPY_LISTEN > 0:
        logging.info(f"Debugpy listening on port {MultiRAG_DEBUGPY_LISTEN}")
        import debugpy

        debugpy.listen(("0.0.0.0", MultiRAG_DEBUGPY_LISTEN))
        logging.info("Waiting for debugger to attach...")

    # ============ 数据库初始化（一次性操作，必须在服务启动前完成）============
    # 这些操作必须在进程启动时执行，不适合放在 lifespan 中
    logging.info("Migrating database schema..." if args.migrate else "Checking database schema...")
    bootstrap_database_schema(migrate=args.migrate)

    # 初始化超级用户（如果指定了 --init-superuser 参数）
    # 必须在数据库表创建后、init_web_data 之前执行
    if args.init_superuser:
        logging.info("Initializing superuser...")
        with db_connection() as db:
            init_superuser(db)
        logging.info("Superuser initialization completed")

    init_web_data()  # 初始化默认数据
    logging.info("Database initialization completed")

    # ============ 获取启动参数 ============
    # 配置项（HOST_IP/HOST_PORT 等）由 settings 惰性 facade 提供，无需初始化即可用；
    # 资源已在模块顶部 bootstrap.ensure_initialized() 中显式创建。

    # ============ 运行时环境配置 ============
    RuntimeConfig.init_env()
    RuntimeConfig.init_config(JOB_SERVER_HOST=settings.HOST_IP, HTTP_PORT=settings.HOST_PORT)

    # ============ 插件系统加载 ============
    logging.info("Loading plugins...")
    GlobalPluginManager.load_plugins()

    # ============ 信号处理注册 ============
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # ============ 启动 FastAPI 应用服务器 ============
    # api/apps/__init__.py 职责：
    # 【模块级别（导入时）】幂等初始化守卫（SECRET_KEY 为 None 时 bootstrap）、
    #   LoginManager/SQLAdmin 初始化、路由注册
    # 【lifespan（应用启动时）】print_rag_settings、update_progress 后台线程、
    #   SMTP、workflow_state_manager
    # 热重载：uvicorn --reload 为新进程，bootstrap 重新执行，天然正确

    # Windows 必须跑 SelectorEventLoop：psycopg3 异步驱动依赖 loop.add_reader/add_writer，
    # 在 ProactorEventLoop 上建连直接抛 InterfaceError（全部 Depends(get_async_db) 路由挂掉，
    # 且经 async_current_user 的宽 except 伪装成 401）。而 uvicorn 的 asyncio_loop_factory
    # 在 win32 且非 reload/多 worker 时恰好返回 ProactorEventLoop——即"不带 --debug 就全挂"。
    # 传自定义工厂导入串是唯一出路：uvicorn>=0.36 用 Runner(loop_factory=...) 显式建循环，
    # set_event_loop_policy(WindowsSelectorEventLoopPolicy()) 会被绕过、设了也无效。
    # 非 Windows 保持 "auto"（有 uvloop 则用 uvloop）。
    loop_setup = "asyncio:SelectorEventLoop" if sys.platform == "win32" else "auto"

    try:
        logging.info(f"MultiRAG server is ready after {time.time() - start_ts}s initialization.")
        uvicorn.run(
            "api.multirag_server:app",
            host=settings.HOST_IP,
            port=settings.HOST_PORT,
            log_level="info",
            access_log=False,
            log_config=None,
            reload=RuntimeConfig.DEBUG,
            loop=loop_setup,
        )
    except Exception:
        logging.exception("Failed to start MultiRAG server")
        stop_event.set()
        stop_event.wait(1)  # 最多等待1秒，stop_event已设置则立即返回
        os.kill(os.getpid(), signal.SIGKILL)
