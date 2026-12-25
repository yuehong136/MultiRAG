import asyncio
import logging
import sys
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordRequestForm
from fastapi_login.exceptions import InvalidCredentialsException
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from api.apps.well_known import router as well_known_router
from api.constants import API_VERSION
from api.db.db_models import APIToken, SessionLocal, User, get_db
from api.db.services import UserService
from api.utils.api_utils import BusinessError, SDKAuthError
from api.utils.web_session import SessionLoginManager, new_session_marker, session_id
from common import settings
from common.constants import RetCode
from common.exceptions import ModelException
from common.log_ctx import bind_log_context
from common.time_utils import current_timestamp, datetime_format
from common.video_protocol import VideoError
from errors.exceptions import AITranslateException
from workflow_v2.workflow_exceptions import NodeExecutionError, WorkflowValidationError
from workflow_v2.workflow_state_manager import workflow_state_manager

description = """
Multi-RAG API helps you do awesome stuff. 🚀

## 本项目旨在构建一个多层次的系统，整合各类大语言模型（LLMs）、工具和服务，支持应用开发和API开放。
"""
tags_metadata = [
    {
        "name": "default",
        "description": "🔐 认证授权 - 获取Access Token和用户认证相关接口",
    },
    {
        "name": "llm",
        "description": "🤖 大语言模型 - LLM相关接口，支持多种模型调用和管理",
        "externalDocs": {
            "description": "问题反馈",
            "url": "https://cake-doom-0c6.notion.site/LLM-1315b7c31d624827a9e5e067475d1a31?pvs=4",
        },
    },
    {
        "name": "workflow",
        "description": "⚡ 工作流引擎 - 工作流编排、执行和管理相关接口",
    },
    {
        "name": "file",
        "description": "📄 文件管理 - 文件上传、下载、管理和处理相关接口",
    },
    {
        "name": "document",
        "description": "📚 文档处理 - 文档解析、向量化和检索相关接口",
    },
    {
        "name": "api",
        "description": "🔧 API管理 - API配置、监控和管理相关接口",
    },
    {
        "name": "openapi_filter",
        "description": "📋 OpenAPI过滤 - OpenAPI文档过滤和裁剪服务",
    },
]

# 在模块顶部（路由定义之前）创建线程池
executor = ThreadPoolExecutor(max_workers=20)  # 可以根据服务器性能调整


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """
    FastAPI 应用生命周期管理
    在应用启动时执行初始化，在关闭时执行清理

    注意：此函数在以下场景会被调用：
    - 正常启动：python api/multirag_server.py
    - 热重载：uvicorn --reload 时每次代码变更
    - 测试环境：TestClient 创建时
    - 多进程：每个 worker 进程启动时
    """
    from api.skills.protocol import selected_protocol

    selected_protocol()
    # ============ 启动时执行的代码 ============
    logging.info("=" * 80)
    logging.info("FastAPI application lifecycle starting...")

    # 1. 显示配置信息
    # 注意：settings.init_settings() 已在模块级别执行（见上方）
    # 无需重复初始化，避免资源浪费
    from api.identity.mcp_issuer.runtime import get_mcp_token_issuer
    from common.app_config import get_app_config
    from common.config_utils import show_configs

    if get_app_config().identity.mcp_issuer.enabled:
        get_mcp_token_issuer()
    if get_app_config().identity.mcp_delegation.enabled:
        from api.identity.mcp_delegation.runtime import activate_mcp_delegation

        activate_mcp_delegation()
    if get_app_config().identity.mcp_interactions.enabled:
        from api.identity.mcp_interactions.runtime import start_mcp_interactions

        await start_mcp_interactions()

    show_configs()
    settings.print_rag_settings()

    # 2. 启动工作流状态管理器
    logging.info("Starting workflow state manager...")
    await workflow_state_manager.start()

    # 3. 启动进度更新线程
    import threading

    from api.multirag_server import stop_event, update_progress

    logging.info("Starting background progress update thread...")
    update_progress_thread = threading.Thread(target=update_progress, daemon=True)
    update_progress_thread.start()

    logging.info("=" * 80)
    logging.info("FastAPI application is ready to accept requests")
    logging.info("=" * 80)

    from api.skills.core_runtime import start_core_worker, stop_core_worker
    from api.skills.runtime import start_skill_worker, stop_skill_worker

    await start_skill_worker()
    await start_core_worker()

    from api.apps.services.agent_background_tasks import stop_agent_tasks
    from api.db import db_models
    from api.db.services.artwork_recovery import recover_artworks
    from api.db.services.edit_worker import recover_edits
    from api.db.services.image_generation_service import recover_flux
    from api.db.services.platform_videos import platform_jobs
    from api.db.services.series_worker import recover_series

    media_tasks = []
    if db_models.async_session_factory:
        media_tasks.append(asyncio.create_task(platform_jobs().run(), name="platform-video-poll"))
        media_tasks.append(asyncio.create_task(recover_flux(), name="platform-flux-poll"))
        media_tasks.append(asyncio.create_task(recover_artworks(), name="platform-artwork-recovery"))
        media_tasks.append(asyncio.create_task(recover_edits(), name="platform-edit-recovery"))
        media_tasks.append(asyncio.create_task(recover_series(), name="platform-series-recovery"))
    try:
        yield  # 这里暂停执行，等待应用程序运行
    finally:
        for task in media_tasks:
            task.cancel()
        if media_tasks:
            await asyncio.gather(*media_tasks, return_exceptions=True)
        await stop_agent_tasks()

    await stop_core_worker()
    await stop_skill_worker()

    # ============ 关闭时执行的代码 ============
    logging.info("=" * 80)
    logging.info("FastAPI application lifecycle shutting down...")
    logging.info("Shutting down update_progress thread")
    stop_event.set()

    logging.info("Shutting down MCP sessions...")
    from api.identity.mcp_interactions.runtime import (
        reset_mcp_interactions,
        stop_mcp_interactions,
    )

    await stop_mcp_interactions()
    reset_mcp_interactions()
    from common.mcp_tool_call_conn import shutdown_all_mcp_sessions

    shutdown_all_mcp_sessions()
    from api.identity.mcp_delegation.runtime import reset_mcp_delegation_service

    reset_mcp_delegation_service()

    logging.info("Shutting down workflow state manager...")
    await workflow_state_manager.shutdown()

    logging.info("FastAPI application lifecycle shutdown completed")
    logging.info("=" * 80)


# Authentication signers (SQLAdmin, session cookies and JWT manager) must all
# capture the initialized shared key. Lifespan runs too late for these objects.
if settings.SECRET_KEY is None:
    settings.init_settings()


# 创建FastAPI实例
app = FastAPI(
    title="Multi-RAG",
    description=description,
    summary="大模型底座接口",
    version="0.9.9",
    terms_of_service="https://cake-doom-0c6.notion.site/4b6c4b3a5338497494620b3dd82e4acc?pvs=4",
    contact={
        "name": "Du Xiaolong",
        "url": "https://github.com/yuehong136?tab=repositories",
        "email": "du13013901711@163.com",
    },
    license_info={
        "name": "Apache 2.0",
        "url": "https://www.apache.org/licenses/LICENSE-2.0.html",
    },
    openapi_tags=tags_metadata,
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan,
)

# A2 public trust metadata intentionally lives at the origin root rather than
# under the versioned application API. It has no user/session dependency and
# returns only the configured public signing-key snapshot.
app.include_router(well_known_router)

# ⚠️ 重要：SQLAdmin 必须在添加中间件之前初始化！
# 这样 SQLAdmin 才能正确注册其路由和内部中间件
try:
    from api.admin.admin_config import setup_admin

    admin = setup_admin(app)
    logging.info("SQLAdmin管理后台已初始化")
except Exception as e:
    logging.exception(f"SQLAdmin管理后台初始化失败: {e}")

# 中间件添加顺序很重要！
# FastAPI 按照相反顺序执行，所以：
# 1. 最先添加的最后执行（外层）
# 2. 最后添加的最先执行（内层）

# 添加Session中间件（最先添加，确保在外层处理 Cookie）
# Session 配置对于 SQLAdmin 认证至关重要
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.SECRET_KEY,
    session_cookie="multirag_session",  # 自定义 cookie 名称
    max_age=86400,  # Session 有效期：24小时
    same_site="lax",  # 允许跨站但有限制
    https_only=False,  # 开发环境设置为 False，生产环境应该是 True
)

# 添加处理CORS（跨域资源共享）的中间件（后添加，在内层）
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # 允许所有来源的请求
    allow_credentials=True,
    allow_methods=["*"],  # 允许所有HTTP方法
    allow_headers=["*"],  # 允许所有请求头
    expose_headers=["Content-Disposition", "Authorization", "X-Cairvo-Methods"],
)

# Recovery has an explicit credentialed-origin policy outside general CORS.
from api.utils.password_recovery import RecoveryOriginMiddleware

app.add_middleware(RecoveryOriginMiddleware)

# Reliable runs bring their own origin rule, so they are answered outside the general CORS.
from api.run_platform.assembly import PilotMiddleware, create_pilot

if (pilot := create_pilot()) is not None:
    app.add_middleware(PilotMiddleware, pilot=pilot)

# request_id 中间件（add_middleware 后添加者在最外层）：置于最外层，
# Session/CORS 及路由的日志全部携带 request_id；生成/透传 X-Request-ID
# 并绑定日志上下文（common/log_ctx），响应头回写
from api.middleware.request_context import AccessLogMiddleware, RequestContextMiddleware

app.add_middleware(AccessLogMiddleware)
app.add_middleware(RequestContextMiddleware)

# # 添加敏感词过滤中间件
# try:
#     from api.middleware.sensitive_word_middleware import SensitiveWordMiddlewareConfig
#     sensitive_word_middleware = SensitiveWordMiddlewareConfig.create_middleware(app)
#     app.add_middleware(type(sensitive_word_middleware),
#                       excluded_paths=sensitive_word_middleware.excluded_paths,
#                       strict_paths=sensitive_word_middleware.strict_paths)
#     logging.info("敏感词过滤中间件已启用")
# except Exception as e:
#     logging.warning(f"敏感词过滤中间件启用失败: {e}")


# 初始化登录管理器，设置密钥和令牌URL
def _load_user_by_api_token(token: str):
    """根据 SDK API token 加载其所属租户的 owner 用户，失败返回 None。

    APIToken.tenant_id 即 owner 用户的 id（与 ragflow 一致），故查到 token 后按
    id 反查用户。
    """
    if not token:
        return None
    try:
        objs = APIToken.query(token=token)
        if not objs:
            logging.warning("_load_user_by_api_token: No matching APIToken")
            return None
        db = SessionLocal()
        try:
            users = UserService.query(db, id=objs[0].tenant_id)
            if not users:
                logging.warning(f"_load_user_by_api_token: No user found for tenant_id={objs[0].tenant_id} from APIToken")
                return None
            return users[0]
        finally:
            db.close()
    except Exception as e:
        logging.warning(f"_load_user_by_api_token got exception {e}")
        return None


class _TokenFallbackLoginManager(SessionLoginManager):
    """同时接受 web 会话 JWT 与 SDK API token 的 LoginManager。

    web JWT 由父类解析；当 JWT 解码/查找失败时，把 Authorization 值当作 SDK API token
    （``APIToken`` 表）反查到 owner 用户返回。这样所有 ``Depends(manager)`` 的
    web 端点（如 ``/v1/chunk/list``）既服务前端会话登录，也服务
    SDK / CLI 的 API key —— 与已支持双认的 ``current_tenant_id`` 行为对齐。

    注意：父类 ``__call__`` 先 ``_get_payload``（JWT 解码）再 ``_get_current_user``，
    SDK token 会在 ``_get_payload`` 阶段抛异常，所以必须在 ``__call__`` 整体兜底，
    而不能只重写 ``get_current_user``。
    """

    async def __call__(self, request: Request, security_scopes: Any = None) -> User:
        try:
            return await super().__call__(request, security_scopes)
        except Exception:
            authorization = request.headers.get("Authorization")
            if authorization:
                parts = authorization.split()
                token = parts[1] if len(parts) >= 2 else parts[0]
                if token.count(".") == 2:
                    raise
                user = _load_user_by_api_token(token)
                if user is not None:
                    return user
            raise


manager = _TokenFallbackLoginManager(settings.SECRET_KEY, token_url="/auth/token", default_expiry=timedelta(days=1))


def create_session_token(user_id: str, *, marker: str | None, expires: timedelta | None = None) -> str:
    """签发 web 会话 JWT，subject 固定为平台 ``User.id``。

    邮箱不是身份：external 账号可以没有邮箱，外部身份源也可能改邮箱。
    所有 web 会话签发都走这里，解析端（``load_user`` 与 Go 侧消费者）按 ID 取人。
    """
    if not user_id:
        raise ValueError("A web session subject needs a user id")
    return manager.create_access_token(data={"sub": user_id, "jti": session_id(marker)}, expires=expires)


@manager.user_loader()
def load_user(user_id: str, db: Session | None = None) -> User | None:
    """按 JWT subject（``User.id``）加载会话用户。

    会话还须通过调用方的 jti 绑定检查。
    """
    if db is None:
        db = SessionLocal()
        close_db = True
    else:
        close_db = False

    try:
        user = UserService.query_session_user(db, user_id)

        # 如果找到用户，检查会话状态
        if user:
            # 检查用户是否被标记为登出状态
            if user.access_token and user.access_token.startswith("INVALID_"):
                logging.warning("User %s has been logged out", user.id)
                return None
            # 日志上下文：本代码库约定 tenant_id 即用户 id（JWT 与 token 两条
            # 鉴权路径都汇于此，绑定一次全请求日志生效）
            bind_log_context(tenant_id=str(user.id))

        return user
    except Exception as e:
        logging.warning(f"load_user got exception {e}")
        return None
    finally:
        if close_db:
            db.close()


# 定义 active_required 依赖函数，用于验证用户激活状态
async def active_required(user=Depends(manager)):
    """
    验证用户是否已激活的依赖函数

    该函数先通过 manager 验证用户登录状态，然后检查用户是否已激活账号

    Args:
        user: 从 manager 获取的已登录用户对象

    Returns:
        User: 已激活的用户对象

    Raises:
        HTTPException: 当用户未激活时

    Example:
        @router.post("/create")
        def create(
            request: CreateRequest,
            db: Session = Depends(get_db),
            user = Depends(active_required)
        ):
            # user 是已登录且已激活的用户对象
            pass
    """
    from fastapi import HTTPException

    # 检查用户是否激活（is_active 是 Boolean 类型）
    if not hasattr(user, "is_active") or not user.is_active:
        raise HTTPException(status_code=403, detail="User isn't active, please activate first.")

    return user


# 定义一个函数，用于搜索API和应用页面的路径
def search_pages_path(page_path):
    app_path_list = [path for path in page_path.glob("*_app.py") if not path.name.startswith(".")]
    api_path_list = [path for path in page_path.glob("*sdk/*.py") if not path.name.startswith(".")]
    app_path_list.extend(api_path_list)
    restful_api_path_list = [path for path in page_path.glob("*restful_apis/*.py") if not path.name.startswith(".")]
    app_path_list.extend(restful_api_path_list)
    return app_path_list


# 定义一个函数，用于注册页面模块到FastAPI应用中
def register_page(page_path: Path) -> None:
    path = f"{page_path}"
    page_name = page_path.stem.removesuffix("_api") if "_api" in path else page_path.stem.removesuffix("_app")
    package_parts = page_path.relative_to(Path(__file__).parent.parent).parts
    module_name = ".".join(("api", *package_parts[:-1], page_name))

    spec = spec_from_file_location(module_name, page_path)
    page = module_from_spec(spec)
    sys.modules[module_name] = page
    spec.loader.exec_module(page)
    sdk_path = "\\sdk\\" if sys.platform.startswith("win") else "/sdk/"
    restful_api_path = "\\restful_apis\\" if sys.platform.startswith("win") else "/restful_apis/"
    url_prefix = f"/api/{API_VERSION}" if sdk_path in path or restful_api_path in path else f"/{API_VERSION}/{page_name}"
    # 确保模块有 router 属性
    if hasattr(page, "router"):
        app.include_router(page.router, prefix=url_prefix, tags=[page_name])
    else:
        logging.warning(f"Module {module_name} does not have 'router' attribute.")


# 定义要搜索页面的目录
pages_dir = [
    Path(__file__).parent,
    Path(__file__).parent.parent / "api" / "apps",
    Path(__file__).parent.parent / "api" / "apps" / "restful_apis",
    Path(__file__).parent.parent / "api" / "apps" / "sdk",
]

# 遍历页面目录，注册每个找到的页面
for directory in pages_dir:
    for path in search_pages_path(directory):
        register_page(path)


@app.exception_handler(VideoError)
async def video_error_handler(request: Request, exc: VideoError) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content={"code": exc.status, "message": exc.code, "data": False}, headers={"Cache-Control": "private, no-store"})


@app.exception_handler(AITranslateException)
def ai_translate_exception_handler(request: Request, exc: AITranslateException):
    return JSONResponse(
        status_code=200,
        content={"status": "error", "message": exc.message},
    )


@app.exception_handler(NodeExecutionError)
def node_execution_error_handler(request: Request, exc: NodeExecutionError):
    return JSONResponse(status_code=200, content={"status": "error", "message": exc.message, "workflow_exe_data": exc.workflow_exe_data})


@app.exception_handler(WorkflowValidationError)
def workflow_validation_error_handler(request: Request, exc: WorkflowValidationError):
    return JSONResponse(
        status_code=500,
        content={
            "status": "error",
            "message": exc.message,
        },
    )


@app.exception_handler(404)
async def not_found_handler(request: Request, exc: Exception) -> JSONResponse:
    """404 的访问日志由中间件记录，未知路径可能包含凭据。"""
    message = f"Not Found: {request.url.path}"
    return JSONResponse(
        status_code=404,
        content={
            "code": RetCode.NOT_FOUND,
            "message": message,
            "data": None,
            "error": "Not Found",
        },
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    """
    统一处理 HTTPException，对 401 返回规范化响应
    """
    if exc.status_code == 401:
        logging.warning("Unauthorized request")
        return JSONResponse(
            status_code=401,
            content={
                "code": RetCode.UNAUTHORIZED,
                "message": exc.detail or "Unauthorized",
                "data": None,
            },
        )
    # 其他 HTTPException 保持默认行为
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
    )


@app.exception_handler(SDKAuthError)
async def sdk_auth_exception_handler(request: Request, exc: SDKAuthError):
    return JSONResponse(
        status_code=RetCode.UNAUTHORIZED,
        content={
            "retcode": exc.retcode,
            "retmsg": exc.retmsg,
            "data": exc.data,
        },
    )


@app.exception_handler(BusinessError)
async def business_error_handler(request: Request, exc: BusinessError):
    return JSONResponse(
        status_code=200,
        content={
            "retcode": exc.retcode,
            "retmsg": exc.retmsg,
            "data": exc.data,
        },
    )


# 定义FastAPI应用的自定义异常处理器
@app.exception_handler(ModelException)
def model_exception_handler(request: Request, exc: ModelException) -> JSONResponse:
    from api.utils.api_utils import model_error_response

    return model_error_response(exc)


@app.exception_handler(Exception)
def custom_exception_handler(request: Request, exc: Exception):
    return JSONResponse(
        status_code=500,
        content={"message": str(exc)},
    )


# 定义一个用于用户登录的路由，生成和返回访问令牌
@app.post("/auth/token", summary="获取Access_token")
def login(data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)) -> dict[str, str]:
    """
    此函数用于处理用户身份验证并生成访问令牌。[目前有效期：1天]

    参数:
    - data (OAuth2PasswordRequestForm): 依赖注入的OAuth2密码请求表单数据，包含用户名（电子邮件）和密码。
    - db (Session): 依赖注入的数据库会话，用于与数据库交互。

    返回:
    - dict: 包含访问令牌和令牌类型的信息字典，如{"access_token": "generated_token", "token_type": "bearer"}。

    异常:
    - InvalidCredentialsException: 如果提供的凭据无效或找不到用户，将引发此异常。

    使用场景:
    - 当客户端通过POST请求访问'/auth/token'端点时，此函数将被异步调用，以验证用户凭据并生成访问令牌。
    """
    if settings.DISABLE_PASSWORD_LOGIN:
        raise HTTPException(status_code=403, detail="Password login is disabled")
    # 提取请求中的用户名（电子邮件）和密码
    email = data.username
    password = data.password

    # 使用UserService查询数据库中是否存在该电子邮件的用户
    user = UserService.query_user(db, email, password, lock=True)

    # 如果用户不存在，则抛出无效凭证异常
    if not user or not user.is_active:
        raise InvalidCredentialsException

    # 统一按照Flask思路：更新数据库会话标识（用于load_user验证）
    marker = new_session_marker()
    user.access_token = marker
    current_ts = current_timestamp()
    current_date = datetime_format(datetime.now())
    user.update_time = current_ts
    user.update_date = current_date
    db.add(user)

    try:
        db.commit()
        # 生成JWT令牌（用于API请求认证）
        jwt_token = create_session_token(user.id, marker=marker)
        # 返回包含JWT令牌和令牌类型的响应
        return {"access_token": jwt_token, "token_type": "bearer"}
    except Exception:
        db.rollback()
        raise InvalidCredentialsException


# 定义一个简单的根端点，返回一条消息
@app.get("/", summary="根目录")
def root():
    return {"message": "进入docs接口调试文档,请在地址后加/docs,需要标准doc文档,请在地址后加/redoc"}
