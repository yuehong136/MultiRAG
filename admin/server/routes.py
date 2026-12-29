import logging
import sys
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from auth import AdminAuth, admin_manager, login_admin, logout_admin
from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi import Path as PathParam
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from responses import APIResponse, error_response, success_response
from roles import RoleMgr
from services import ConfigMgr, EnvironmentsMgr, SandboxMgr, ServiceMgr, SettingsMgr, UserMgr, UserServiceMgr
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from api.apps.services import ingestion_task_service
from api.common.exceptions import AdminException
from api.db.db_models import User, get_async_db, get_db
from api.db.services.system_settings_service import SystemSettingsService
from api.db.services.user_service import UserListFilter
from api.model_catalog import router as catalog_router
from api.system_settings import VariableSet, read_variable_update, reject_legacy_selector
from api.utils.api_utils import generate_beta_api_token, generate_confirmation_token
from api.utils.health_utils import run_health_checks_async
from api.web_login.enterprise_connections import EnterpriseConnectionError, list_enterprise_connections, set_web_login
from api.web_login.feishu_settings import FeishuSettingsError, load_feishu_settings_sync, save_admin_settings
from api.web_login.registration_review import RegistrationReviewError, approve_request, list_requests, reject_request
from common import settings
from common.log_utils import get_log_levels, set_log_level
from common.time_utils import current_timestamp, datetime_format
from common.versions import OPEN_SOURCE_VERSION, get_multirag_version

# ========== 请求/响应模型定义 ==========


class LoginRequest(BaseModel):
    """管理员登录请求"""

    email: str = Field(..., description="管理员邮箱")
    password: str = Field(..., description="加密后的密码")

    model_config = ConfigDict(json_schema_extra={"example": {"email": "admin@datav.com", "password": "encrypted_password_string"}})


class UserCreate(BaseModel):
    """创建用户请求"""

    username: str = Field(..., description="用户名")
    password: str = Field(..., min_length=6, description="密码")
    role: str = Field(default="user", description="用户角色")

    model_config = ConfigDict(json_schema_extra={"example": {"username": "test_user", "password": "password123", "role": "user"}})


class PasswordUpdate(BaseModel):
    """密码更新请求"""

    new_password: str = Field(..., min_length=6, description="新密码")

    model_config = ConfigDict(json_schema_extra={"example": {"new_password": "newpassword123"}})


class UserResponse(BaseModel):
    """用户响应信息"""

    email: str
    nickname: str
    create_date: datetime | None = None
    is_active: bool | None = None
    is_current: bool = False

    model_config = ConfigDict(from_attributes=True)


class UserDetail(BaseModel):
    """用户详细信息"""

    email: str
    nickname: str
    is_active: bool
    create_date: datetime | None = None

    model_config = ConfigDict(from_attributes=True)


class ActivateStatusUpdate(BaseModel):
    """用户激活状态更新请求"""

    activate_status: str = Field(..., description="激活状态 ('on' 或 'off')")

    model_config = ConfigDict(json_schema_extra={"example": {"activate_status": "on"}})


class ServiceResponse(BaseModel):
    """管理员服务状态。"""

    type: str
    name: str
    host: str
    port: int
    status: str
    elapsed: str
    message: str

    model_config = ConfigDict(extra="forbid")


# ========== 路由定义 ==========

probe_router = APIRouter(tags=["health"])
admin_router = APIRouter(tags=["admin"])
admin_router.include_router(catalog_router, dependencies=[Depends(admin_manager)])


@probe_router.get("/")
@probe_router.get("/live")
async def live() -> APIResponse[None]:
    return success_response()


@probe_router.get("/healthz")
async def healthz(response: Response, db: AsyncSession = Depends(get_async_db)) -> APIResponse[dict[str, str]]:
    result, _ = await run_health_checks_async(db)
    # Public probes must not expose addresses or exception details.
    components = {name: result.get(name, "nok") for name in ("db", "redis", "message_queue", "doc_engine", "storage")}
    ready = all(status == "ok" for status in components.values())
    components["status"] = "ok" if ready else "nok"
    if not ready:
        response.status_code = 500
        return error_response("Service unavailable", 500, components)
    return success_response(components)


@admin_router.get("/ping", summary="健康检查", description="简单的健康检查端点，返回 PONG")
def ping():
    """健康检查端点"""
    return success_response(message="pong")


@admin_router.get("/store")
@admin_router.get("/cache")
@admin_router.get("/queue")
@admin_router.get("/engine")
def ping_dependency(request: Request, _user: User = Depends(admin_manager)) -> APIResponse[str]:
    target = request.url.path.rstrip("/").rsplit("/", 1)[-1]
    try:
        if target == "engine":
            health = settings.docStoreConn.health()
            ready = health.get("status") in {"green", "yellow"} and not health.get("timed_out")
        elif target == "store":
            storage = settings.STORAGE_IMPL
            ready = getattr(storage, "probe", storage.health)() is True
        else:
            # The production task queue and cache share the Redis connection.
            from core.utils.redis_conn import REDIS_CONN

            ready = REDIS_CONN.REDIS.ping() is True
            if ready and target == "queue":
                REDIS_CONN.REDIS.xlen(settings.get_svr_queue_name(0))
        if ready:
            return success_response(data="SUCCESS")
    except Exception as error:
        logging.warning("Admin %s probe failed (%s)", target, type(error).__name__)
    return error_response("Service unavailable", 503)


@admin_router.get("/bucket/{bucket}/objects")
def list_bucket_objects(bucket: Annotated[str, PathParam(pattern=r"^[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,254}$")], _user: User = Depends(admin_manager)) -> APIResponse[list[str]]:
    try:
        return success_response(data=sorted(settings.STORAGE_IMPL.list_objects(bucket)))
    except Exception as error:
        logging.warning("Admin object listing failed (%s)", type(error).__name__)
        return error_response("Object listing unavailable", 503)


@admin_router.post("/login", summary="管理员登录", description="管理员登录接口，返回JWT token用于后续请求认证")
def admin_login(request: LoginRequest, db: Session = Depends(get_db)):
    """管理员登录"""
    try:
        return login_admin(db, request.email, request.password)
    except AdminException as e:
        return error_response(e.message, e.code)
    except Exception as e:
        logging.exception(f"Login error: {e}")
        return error_response(str(e), 500)


@admin_router.post("/logout", summary="管理员登出", description="管理员登出，使当前 token 失效")
def admin_logout(user: User = Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[bool]:
    """管理员登出"""
    try:
        logout_admin(db, user)
        return success_response(True, "Logout successfully")
    except Exception as e:
        logging.exception(f"Logout error: {e}")
        return error_response(str(e), 500)


@admin_router.get("/auth", response_model=APIResponse[None], summary="验证管理员身份", description="验证当前用户是否具有管理员权限（兼容旧版 HTTP Basic Auth）")
def auth_admin(auth: AdminAuth) -> APIResponse[None]:
    """
    验证管理员身份（旧接口，使用 HTTP Basic Auth）

    ⚠️ 已废弃：建议使用 JWT token 认证
    新客户端应该使用 /login 获取 token，然后在请求头中携带 token
    """
    try:
        username, db = auth
        return success_response(None, "Admin is authorized", 0)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.get("/verify", response_model=APIResponse[None], summary="验证 JWT token 有效性", description="验证当前 JWT token 是否有效且用户具有管理员权限")
def verify_admin(user=Depends(admin_manager)) -> APIResponse[None]:
    """验证 JWT token 有效性（推荐使用）"""
    try:
        return success_response(None, f"Admin {user.email} is authorized", 0)
    except Exception as e:
        return error_response(str(e), 500)


def _user_list_filter(request: Request) -> UserListFilter:
    params = request.query_params
    if request.headers.get("content-length", "0") != "0" or "transfer-encoding" in request.headers:
        raise AdminException("User filters must be supplied in the query string")
    for key in params:
        if len(params.getlist(key)) > 1:
            raise AdminException("Duplicate user filter")

    def nonnegative(key: str, default: int) -> int:
        if key not in params:
            return default
        raw = params[key]
        if not raw.isascii() or not raw.isdecimal() or len(raw) > 19 or int(raw) > sys.maxsize:
            raise AdminException(f"{key} must be a nonnegative integer")
        return int(raw)

    page = nonnegative("page", 0)
    limit = nonnegative("page_size", 10) if "page" in params or "page_size" in params else None
    if limit is not None and (limit == 0 or page * limit > sys.maxsize):
        raise AdminException("Invalid page size or offset")
    nonnegative("top", 0)
    nonnegative("days", 0)
    if nonnegative("quota", 0) > 100:
        raise AdminException("Quota must be at most 100")
    order = params.get("order", "").lower() or "email"
    if params.get("role") or params.get("plan") or any(key in params for key in ("top", "days", "quota")) or order in {"documents", "storage", "index", "quota"}:
        raise AdminException("Enterprise user filtering is not supported", 501)

    statuses = {"active": True, "true": True, "1": True, "inactive": False, "false": False, "0": False, "all": None, "": None}
    status = params.get("status", "").lower()
    if status not in statuses:
        raise AdminException("Invalid user status")
    sort = params.get("sort", "").lower()
    if sort not in {"", "asc", "ascending", "desc", "descending"}:
        raise AdminException("Invalid sort direction")
    return UserListFilter(
        keyword=params.get("keyword", "").strip(),
        active=statuses[status],
        order="is_active" if order == "status" else order,
        descending=sort in {"desc", "descending"},
        offset=page * (limit or 0),
        limit=limit,
    )


@admin_router.get("/users", response_model=APIResponse[list[UserResponse]], summary="查询用户")
def list_users(request: Request, response: Response, user: User = Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[list[UserResponse]]:
    """不传分页参数时返回全部匹配用户。page 从 0 开始，page_size 默认 10。
    keyword 搜索邮箱和昵称，status 选择 active 或 inactive，order 指定排序字段，sort 选择 asc 或 desc。
    """
    try:
        users = UserMgr.get_all_users(db, _user_list_filter(request))
        for row in users:
            row["is_current"] = row["email"] == user.email
        return success_response(users, "List users", 0)
    except AdminException as exc:
        response.status_code = exc.code
        return error_response(exc.message, exc.code)
    except ValueError:
        response.status_code = 400
        return error_response("Invalid user order", 400)
    except Exception:
        logging.exception("Failed to list users")
        response.status_code = 500
        return error_response("Could not list users", 500)


@admin_router.post("/users", response_model=APIResponse[dict], summary="创建用户", description="创建一个新用户")
def create_user(user_data: UserCreate, user=Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[dict]:
    """创建新用户"""
    try:
        res = UserMgr.create_user(db, user_data.username, user_data.password, user_data.role)
        if res["success"]:
            user_info = {key: value for key, value in res["user_info"].items() if key not in {"password", "access_token"}}
            logging.info("Admin created user: user_id=%s", user_info.get("id"))
            return success_response(user_info, "User created successfully")
        else:
            logging.warning(f"Failed to create user: {res}")
            return error_response("create user failed")

    except AdminException as e:
        logging.warning(f"AdminException in create_user: {e.message}")
        return error_response(e.message, e.code)
    except Exception as e:
        logging.exception(f"Exception in create_user: {e}")
        return error_response(str(e), 500)


@admin_router.delete("/users/{username}", response_model=APIResponse[None], summary="删除用户", description="删除指定用户及其所有数据")
def delete_user(username: str, user=Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[None]:
    """删除用户"""
    try:
        res = UserMgr.delete_user(db, username)
        if res["success"]:
            return success_response(None, res["message"])
        else:
            return error_response(res["message"])

    except AdminException as e:
        return error_response(e.message, e.code)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.put("/users/{username}/password", response_model=APIResponse[None], summary="修改用户密码", description="修改指定用户的密码")
def change_password(username: str, password_data: PasswordUpdate, user=Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[None]:
    """修改用户密码"""
    try:
        msg = UserMgr.update_user_password(db, username, password_data.new_password)
        return success_response(None, msg)

    except AdminException as e:
        return error_response(e.message, e.code)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.put("/users/{username}/activate", response_model=APIResponse[None], summary="更新用户激活状态", description="更新指定用户的激活状态（启用/停用）")
def alter_user_activate_status(username: str, status_data: ActivateStatusUpdate, user=Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[None]:
    """更新用户激活状态"""
    try:
        if user.email == username:
            return error_response(f"can't alter current user status: {username}", 409)
        msg = UserMgr.update_user_activate_status(db, username, status_data.activate_status)
        return success_response(None, msg)
    except AdminException as e:
        return error_response(e.message, e.code)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.put("/users/{username}/admin", response_model=APIResponse[None], summary="授予管理员权限", description="授予指定用户管理员权限")
def grant_admin(username: str, user=Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[None]:
    """授予管理员权限"""
    try:
        if user.email == username:
            return error_response(f"can't grant current user: {username}", 409)
        msg = UserMgr.grant_admin(db, username)
        return success_response(None, msg)
    except AdminException as e:
        return error_response(e.message, e.code)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.delete("/users/{username}/admin", response_model=APIResponse[None], summary="撤销管理员权限", description="撤销指定用户管理员权限")
def revoke_admin(username: str, user=Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[None]:
    """撤销管理员权限"""
    try:
        if user.email == username:
            return error_response(f"can't grant current user: {username}", 409)
        msg = UserMgr.revoke_admin(db, username)
        return success_response(None, msg)
    except AdminException as e:
        return error_response(e.message, e.code)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.get("/logs", status_code=501, response_model=APIResponse[None], summary="用户操作日志（仅企业版）")
def list_user_operation_logs(request: Request, response: Response, _user: User = Depends(admin_manager)) -> APIResponse[None]:
    query = request.query_params
    if not query.get("user_name", "").strip() or any(key not in {"user_name", "days"} or len(query.getlist(key)) != 1 for key in query):
        response.status_code = 400
        return error_response("Invalid operation log query", 400)
    days = query.get("days", "7")
    if not days.isascii() or not days.isdigit() or len(days) > 19 or not 0 < int(days) <= sys.maxsize:
        response.status_code = 400
        return error_response("Invalid days", 400)
    return error_response("Operation logs are not supported", 501)


def _token_stats_report(request: Request, response: Response, report: Literal["user", "users", "summary"]) -> APIResponse[None]:
    """Validate the enterprise query without reporting invented zero usage."""
    query = request.query_params
    fields = {"user": {"user_name", "granularity"}, "users": {"top"}, "summary": set()}
    allowed = fields[report] | {"from", "to"}
    if any(key not in allowed or len(query.getlist(key)) != 1 or not value.strip() for key, value in query.items()):
        response.status_code = 400
        return error_response("Invalid statistics query", 400)
    if report == "user" and ("user_name" not in query or query.get("granularity", "hour").lower() not in {"hour", "day", "month"}):
        response.status_code = 400
        return error_response("Invalid user name or granularity", 400)
    if report == "users":
        top = query.get("top", "")
        if not top.isascii() or not top.isdigit() or len(top) > 19 or not 0 < int(top) <= sys.maxsize:
            response.status_code = 400
            return error_response("Invalid top", 400)
    now = datetime.now(UTC)
    start = query.get("from", (now - timedelta(days=7)).strftime("%Y-%m-%d"))
    end = query.get("to", now.strftime("%Y-%m-%d %H:%M:%S"))
    if len(start) == 10:
        start += " 00:00:00"
    if len(end) == 10:
        end += " 23:59:59"
    try:
        pattern = "%Y-%m-%d %H:%M:%S"
        if start > end or any(datetime.strptime(bound, pattern).isoformat(sep=" ") != bound for bound in (start, end)):
            raise ValueError
    except ValueError:
        response.status_code = 400
        return error_response("Invalid statistics date or range", 400)
    return error_response("API token statistics are not supported", 501)


@admin_router.get("/stats/token", status_code=501, response_model=APIResponse[None], summary="用户令牌用量（仅企业版）")
def get_token_stats(request: Request, response: Response, _user: User = Depends(admin_manager)) -> APIResponse[None]:
    return _token_stats_report(request, response, "user")


@admin_router.get("/stats/token/users", status_code=501, response_model=APIResponse[None], summary="用户令牌用量排行（仅企业版）")
def get_token_users_stats(request: Request, response: Response, _user: User = Depends(admin_manager)) -> APIResponse[None]:
    return _token_stats_report(request, response, "users")


@admin_router.get("/stats/token/summary", status_code=501, response_model=APIResponse[None], summary="令牌用量汇总（仅企业版）")
def get_token_stats_summary(request: Request, response: Response, _user: User = Depends(admin_manager)) -> APIResponse[None]:
    return _token_stats_report(request, response, "summary")


@admin_router.get("/users/plan/summary", status_code=501, response_model=APIResponse[None], summary="用户套餐汇总（仅企业版）")
def show_users_plan_summary(_user: User = Depends(admin_manager)) -> APIResponse[None]:
    """An authorized client can distinguish an unsupported report from an empty one."""
    return error_response("User plan summary is not supported", 501)


@admin_router.get("/users/plan", status_code=501, response_model=APIResponse[None], summary="用户套餐配额（仅企业版）")
def show_users_plan_quota(quota: Annotated[int, Query(ge=0, le=100)] = 0, _user: User = Depends(admin_manager)) -> APIResponse[None]:
    return error_response("User plan quota is not supported", 501)


@admin_router.get("/users/{username}", response_model=APIResponse[UserDetail], summary="获取用户详情", description="获取指定用户的详细信息")
def get_user_details(username: str, user=Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[UserDetail]:
    """获取用户详细信息"""
    try:
        user_details = UserMgr.get_user_details(db, username)
        return success_response(user_details)
    except AdminException as e:
        return error_response(e.message, e.code)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.get("/users/{username}/datasets", response_model=APIResponse[list[dict]], summary="获取用户的知识库列表", description="获取指定用户的所有知识库")
def get_user_datasets(username: str, user=Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[list[dict]]:
    """获取用户的知识库列表"""
    try:
        datasets_list = UserServiceMgr.get_user_datasets(db, username)
        return success_response(datasets_list)
    except AdminException as e:
        return error_response(e.message, e.code)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.get("/users/{username}/agents", response_model=APIResponse[list[dict]], summary="获取用户的Agent列表", description="获取指定用户的所有Agent")
def get_user_agents(username: str, user=Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[list[dict]]:
    """获取用户的Agent列表"""
    try:
        agents_list = UserServiceMgr.get_user_agents(db, username)
        return success_response(agents_list)
    except AdminException as e:
        return error_response(e.message, e.code)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.get("/services", response_model=APIResponse[list[ServiceResponse]], summary="获取所有服务")
def get_services(response: Response, user: User = Depends(admin_manager)) -> APIResponse[list[ServiceResponse]]:
    response.headers["Cache-Control"] = "no-store"
    try:
        return success_response(ServiceMgr.get_all_services())
    except Exception:
        response.status_code = 500
        return error_response("Service inventory unavailable", 500)


@admin_router.get("/service_types/{service_type}", response_model=APIResponse[list[ServiceResponse]], summary="按类型获取服务")
def get_services_by_type(service_type: str, response: Response, user: User = Depends(admin_manager)) -> APIResponse[list[ServiceResponse]]:
    response.headers["Cache-Control"] = "no-store"
    try:
        return success_response(ServiceMgr.get_services_by_type(service_type))
    except Exception:
        response.status_code = 500
        return error_response("Service inventory unavailable", 500)


@admin_router.get("/services/{service_name}", response_model=APIResponse[ServiceResponse], summary="按名称获取服务详情")
def get_service(service_name: str, response: Response, user: User = Depends(admin_manager)) -> APIResponse[ServiceResponse]:
    response.headers["Cache-Control"] = "no-store"
    try:
        return success_response(ServiceMgr.get_service_details(service_name))
    except AdminException as exc:
        response.status_code = exc.code
        return error_response(exc.message, exc.code)
    except Exception:
        response.status_code = 500
        return error_response("Service inventory unavailable", 500)


@admin_router.delete("/services/{service_name}", response_model=APIResponse[dict], summary="关闭服务")
@admin_router.put("/services/{service_name}", response_model=APIResponse[dict], summary="重启服务")
def control_service(service_name: str, response: Response, user: User = Depends(admin_manager)) -> APIResponse[dict]:
    response.headers["Cache-Control"] = "no-store"
    try:
        ServiceMgr.require_service(service_name)
    except AdminException as exc:
        response.status_code = exc.code
        return error_response(exc.message, exc.code)
    except Exception:
        response.status_code = 500
        return error_response("Service inventory unavailable", 500)
    response.status_code = 501
    return error_response("Service control is not implemented", 501)


class RoleCreate(BaseModel):
    """创建角色请求"""

    role_name: str = Field(..., description="角色名称")
    description: str = Field(default="", description="角色描述")


@admin_router.post("/roles", response_model=APIResponse[dict], summary="创建角色", description="创建一个新角色")
def create_role(role_data: RoleCreate, user=Depends(admin_manager)) -> APIResponse[dict]:
    """创建角色"""
    try:
        res = RoleMgr.create_role(role_data.role_name, role_data.description)
        return success_response(res)
    except Exception as e:
        return error_response(str(e), 500)


class RoleUpdate(BaseModel):
    """更新角色请求"""

    description: str = Field(..., description="角色描述")


@admin_router.put("/roles/{role_name}", response_model=APIResponse[dict], summary="更新角色", description="更新角色描述")
def update_role(role_name: str, role_data: RoleUpdate, user=Depends(admin_manager)) -> APIResponse[dict]:
    """更新角色"""
    try:
        res = RoleMgr.update_role_description(role_name, role_data.description)
        return success_response(res)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.delete("/roles/{role_name}", response_model=APIResponse[dict], summary="删除角色", description="删除指定角色")
def delete_role(role_name: str, user=Depends(admin_manager)) -> APIResponse[dict]:
    """删除角色"""
    try:
        res = RoleMgr.delete_role(role_name)
        return success_response(res)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.get("/roles", response_model=APIResponse[list[dict]], summary="获取所有角色", description="获取系统中所有角色的列表")
def list_roles(user=Depends(admin_manager)) -> APIResponse[list[dict]]:
    """获取所有角色"""
    try:
        res = RoleMgr.list_roles()
        return success_response(res)
    except Exception as e:
        return error_response(str(e), 500)


# Enterprise operations have no backend here. Authenticate before returning
# the unsupported status and never parse or reflect uploads or credentials.
@admin_router.get("/roles/permission", status_code=501)
@admin_router.get("/sensitive-words", status_code=501)
@admin_router.post("/sensitive-words", status_code=501)
@admin_router.get("/email/verification", status_code=501)
@admin_router.post("/email/verification", status_code=501)
@admin_router.get("/white-list", status_code=501)
@admin_router.post("/white-list", status_code=501)
@admin_router.post("/white-list/batch", status_code=501)
@admin_router.delete("/white-list/batch", status_code=501)
def unsupported_enterprise_operation(_user: User = Depends(admin_manager)) -> APIResponse[None]:
    return error_response("Enterprise operation is not supported", 501)


@admin_router.put("/white-list/{entry_id}", status_code=501)
@admin_router.delete("/white-list/{entry_id}", status_code=501)
def unsupported_allowlist_update(entry_id: int, _user: User = Depends(admin_manager)) -> APIResponse[None]:
    return error_response("Enterprise operation is not supported", 501)


@admin_router.get("/roles/{role_name}/permission", response_model=APIResponse[dict], summary="获取角色权限", description="获取指定角色的权限配置")
def get_role_permission(role_name: str, user=Depends(admin_manager)) -> APIResponse[dict]:
    """获取角色权限"""
    try:
        res = RoleMgr.get_role_permission(role_name)
        return success_response(res)
    except Exception as e:
        return error_response(str(e), 500)


class PermissionGrant(BaseModel):
    """授予权限请求"""

    actions: list[str] = Field(..., description="操作列表")
    resource: str = Field(..., description="资源名称")


@admin_router.post("/roles/{role_name}/permission", response_model=APIResponse[dict], summary="授予角色权限", description="为指定角色授予权限")
def grant_role_permission(role_name: str, perm_data: PermissionGrant, user=Depends(admin_manager)) -> APIResponse[dict]:
    """授予角色权限"""
    try:
        res = RoleMgr.grant_role_permission(role_name, perm_data.actions, perm_data.resource)
        return success_response(res)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.delete("/roles/{role_name}/permission", response_model=APIResponse[dict], summary="撤销角色权限", description="撤销指定角色的权限")
def revoke_role_permission(role_name: str, perm_data: PermissionGrant, user=Depends(admin_manager)) -> APIResponse[dict]:
    """撤销角色权限"""
    try:
        res = RoleMgr.revoke_role_permission(role_name, perm_data.actions, perm_data.resource)
        return success_response(res)
    except Exception as e:
        return error_response(str(e), 500)


class UserRoleUpdate(BaseModel):
    """更新用户角色请求"""

    role_name: str = Field(..., description="角色名称")


@admin_router.put("/users/{user_name}/role", response_model=APIResponse[dict], summary="更新用户角色", description="更新指定用户的角色")
def update_user_role(user_name: str, role_data: UserRoleUpdate, user=Depends(admin_manager)) -> APIResponse[dict]:
    """更新用户角色"""
    try:
        res = RoleMgr.update_user_role(user_name, role_data.role_name)
        return success_response(res)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.get("/users/{user_name}/permission", response_model=APIResponse[dict], summary="获取用户权限", description="获取指定用户的权限配置")
def get_user_permission(user_name: str, user=Depends(admin_manager)) -> APIResponse[dict]:
    """获取用户权限"""
    try:
        res = RoleMgr.get_user_permission(user_name)
        return success_response(res)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.put("/variables", response_model=APIResponse[None], summary="设置系统变量", description="设置或更新一个系统变量的值")
def set_variable(user=Depends(admin_manager), data: VariableSet = Depends(read_variable_update), db: Session = Depends(get_db)) -> APIResponse[None]:
    """设置系统变量"""
    try:
        SettingsMgr.update_by_name(db, data.var_name, data.var_value)
        return success_response(None, "Set variable successfully")
    except AdminException as e:
        return error_response(e.message, e.code)
    except Exception:
        return error_response("System variable operation failed", 500)


@admin_router.get("/variables/{var_name:path}", response_model=APIResponse[list[dict]], summary="按名称获取系统变量")
@admin_router.get("/variables", response_model=APIResponse[list[dict]], summary="获取系统变量", description="获取所有系统变量或按名称查询")
def get_variable(var_name: str | None = None, user=Depends(admin_manager), _selector: None = Depends(reject_legacy_selector), db: Session = Depends(get_db)) -> APIResponse[list[dict]]:
    """获取系统变量"""
    try:
        if var_name is not None:
            res = SettingsMgr.get_by_name(db, SystemSettingsService.decode_name(var_name))
        else:
            res = SettingsMgr.get_all(db)
        return success_response(res)
    except AdminException as e:
        return error_response(e.message, e.code)
    except Exception:
        return error_response("System variable operation failed", 500)


@admin_router.get("/configs", response_model=APIResponse[list[dict]], summary="获取服务配置列表", description="获取所有服务配置信息")
def get_configs(response: Response, user: User = Depends(admin_manager)) -> APIResponse[list[dict]]:
    response.headers["Cache-Control"] = "no-store"
    try:
        return success_response(ConfigMgr.get_all())
    except Exception:
        response.status_code = 500
        return error_response("Service configuration unavailable", 500)


@admin_router.get("/environments", response_model=APIResponse[list[dict]], summary="获取环境变量列表", description="获取系统关键环境变量信息")
def get_environments(user=Depends(admin_manager)) -> APIResponse[list[dict]]:
    """获取环境变量列表"""
    try:
        res = list(EnvironmentsMgr.get_all())
        return success_response(res)
    except AdminException as e:
        return error_response(e.message, e.code)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.post("/users/{username}/keys", response_model=APIResponse[dict], summary="为用户生成 API Token", description="为指定用户生成一个新的 API Token")
def generate_user_api_key(username: str, user=Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[dict]:
    """为用户生成 API Token"""
    try:
        user_details = UserMgr.get_user_details(db, username)
        if not user_details:
            return error_response("User not found!", 404)
        tenants = UserServiceMgr.get_user_tenants(db, username)
        if not tenants:
            return error_response("Tenant not found!", 404)
        tenant_id: str = tenants[0]["tenant_id"]
        key: str = generate_confirmation_token()
        obj: dict = {
            "tenant_id": tenant_id,
            "token": key,
            "name": "admin-generated",
            "beta": generate_beta_api_token(),
            "create_time": current_timestamp(),
            "create_date": datetime_format(datetime.now()),
            "update_time": None,
            "update_date": None,
        }
        if not UserMgr.save_api_key(db, obj):
            return error_response("Failed to generate API key!", 500)
        return success_response(obj, "API key generated successfully")
    except AdminException as e:
        return error_response(e.message, e.code)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.get("/users/{username}/keys", response_model=APIResponse[list[dict]], summary="获取用户的 API Token 列表", description="获取指定用户的所有 API Token")
def get_user_api_keys(username: str, user=Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[list[dict]]:
    """获取用户的 API Token 列表"""
    try:
        api_keys = UserMgr.get_user_api_key(db, username)
        return success_response(api_keys, "Get user API keys")
    except AdminException as e:
        return error_response(e.message, e.code)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.delete("/users/{username}/keys/{key}", response_model=APIResponse[None], summary="删除用户的 API Token", description="删除指定用户的某个 API Token")
def delete_user_api_key(username: str, key: str, user=Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[None]:
    """删除用户的 API Token"""
    try:
        deleted = UserMgr.delete_api_key(db, username, key)
        if deleted:
            return success_response(None, "API key deleted successfully")
        else:
            return error_response("API key not found or could not be deleted", 404)
    except AdminException as e:
        return error_response(e.message, e.code)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.get("/version", response_model=APIResponse[dict], summary="获取版本信息", description="获取 MultiRAG 版本信息")
def show_version(user: User = Depends(admin_manager)) -> APIResponse[dict]:
    """获取版本信息"""
    try:
        res = {"version": get_multirag_version(), "version_type": OPEN_SOURCE_VERSION}
        return success_response(res)
    except Exception as e:
        return error_response(str(e), 500)


# ========== 沙箱 provider 配置 ==========


class SandboxConfigSet(BaseModel):
    """设置沙箱 provider 配置请求"""

    provider_type: str = Field(..., description="provider 标识，如 self_managed / local / ssh / aliyun_codeinterpreter / e2b / tenki")
    config: dict[str, Any] = Field(default_factory=dict, description="provider 配置；省略密钥保留，显式空字符串清除")
    set_active: StrictBool = Field(default=True, description="为 True 时同时切换激活 provider")

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "provider_type": "self_managed",
                "config": {"endpoint": "http://sandbox-executor-manager:9385"},
                "set_active": True,
            }
        }
    )


class SandboxTestRequest(BaseModel):
    """测试沙箱 provider 连通性请求"""

    provider_type: str = Field(..., description="provider 标识")
    config: dict[str, Any] = Field(default_factory=dict, description="provider 配置；省略密钥保留，显式空字符串清除")

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "provider_type": "self_managed",
                "config": {"endpoint": "http://sandbox-executor-manager:9385"},
            }
        }
    )


@admin_router.get("/sandbox/providers", response_model=APIResponse[list[dict]], summary="列出沙箱 provider", description="列出所有可用的沙箱 provider 及其元数据")
def list_sandbox_providers(user=Depends(admin_manager)) -> APIResponse[list[dict]]:
    """列出所有可用的沙箱 provider"""
    try:
        res = SandboxMgr.list_providers()
        return success_response(res)
    except AdminException as e:
        return error_response(e.message, e.code)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.get("/sandbox/providers/{provider_id}/schema", response_model=APIResponse[dict], summary="获取沙箱 provider 配置 schema", description="获取指定 provider 的配置 schema")
def get_sandbox_provider_schema(provider_id: str, user=Depends(admin_manager)) -> APIResponse[dict]:
    """获取指定 provider 的配置 schema"""
    try:
        res = SandboxMgr.get_provider_config_schema(provider_id)
        return success_response(res)
    except AdminException as e:
        return error_response(e.message, e.code)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.get("/sandbox/config", response_model=APIResponse[dict], summary="获取当前沙箱配置", description="获取当前激活的沙箱 provider 及其配置")
def get_sandbox_config(provider_type: str | None = None, user: Any = Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[dict]:
    """获取当前沙箱配置"""
    try:
        res = SandboxMgr.get_config(db, provider_type)
        return success_response(res)
    except AdminException as e:
        return error_response(e.message, e.code)
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.post("/sandbox/config", response_model=APIResponse[dict], summary="设置沙箱配置", description="设置沙箱 provider 配置")
def set_sandbox_config(data: SandboxConfigSet, user: Any = Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[dict]:
    """设置沙箱 provider 配置"""
    try:
        logging.info(f"set_sandbox_config: provider_type={data.provider_type}, set_active={data.set_active}")
        logging.info(f"set_sandbox_config: config keys={list(data.config.keys())}")
        res = SandboxMgr.set_config(db, data.provider_type, data.config, data.set_active)
        return success_response(res, "Sandbox configuration updated successfully")
    except AdminException as e:
        logging.exception("set_sandbox_config AdminException")
        return error_response(e.message, e.code)
    except Exception as e:
        logging.exception("set_sandbox_config unexpected error")
        return error_response(str(e), 500)


@admin_router.post("/sandbox/test", response_model=APIResponse[dict], summary="测试沙箱连通性", description="测试与沙箱 provider 的连通性")
def test_sandbox_connection(data: SandboxTestRequest, user: Any = Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[dict]:
    """测试与沙箱 provider 的连通性"""
    try:
        res = SandboxMgr.test_connection(db, data.provider_type, data.config)
        return success_response(res)
    except AdminException as e:
        return error_response(e.message, e.code)
    except Exception as e:
        return error_response(str(e), 500)


class LogLevelRequest(BaseModel):
    """设置日志级别请求"""

    pkg_name: str = Field("root", min_length=1, description='包名 (如 "core.utils.es_conn")')
    level: str = Field(..., description="日志级别 (DEBUG, INFO, WARNING, ERROR)")

    model_config = ConfigDict(json_schema_extra={"example": {"pkg_name": "core.utils.es_conn", "level": "DEBUG"}})


@admin_router.get("/config/log", response_model=APIResponse[dict], summary="获取日志级别", description="获取所有包的当前日志级别")
def get_logger_levels(user=Depends(admin_manager)) -> APIResponse[dict]:
    """获取所有包的当前日志级别"""
    try:
        res = get_log_levels()
        return success_response(res, "Get log levels")
    except Exception as e:
        return error_response(str(e), 500)


@admin_router.put("/config/log", response_model=APIResponse[dict], summary="设置日志级别", description="设置指定包的日志级别")
def set_logger_level(data: LogLevelRequest, user=Depends(admin_manager)) -> APIResponse[dict]:
    """设置指定包的日志级别"""
    try:
        success = set_log_level(data.pkg_name, data.level)
        if success:
            return success_response({"pkg_name": data.pkg_name, "level": data.level}, "Log level updated successfully")
        return error_response(f"Invalid log level: {data.level}", 400)
    except Exception as e:
        return error_response(str(e), 500)


# ========== 飞书网页登录（基础层，EIM-ADR-29） ==========


class FeishuLoginSettingsUpdate(BaseModel):
    """飞书登录配置的部分更新；未出现的字段保持不变。"""

    model_config = ConfigDict(extra="forbid")

    enabled: StrictBool | None = Field(default=None, description="是否在登录页提供飞书登录")
    app_id: str | None = Field(default=None, max_length=128, description="飞书应用 App ID")
    app_secret: str | None = Field(default=None, max_length=256, description="只写：新的 App Secret")
    clear_app_secret: StrictBool = Field(default=False, description="删除后台保存的 App Secret")
    domain: Literal["feishu", "lark"] | None = Field(default=None, description="飞书或 Lark 国际版")
    redirect_uri: str | None = Field(default=None, max_length=1024, description="飞书后台登记的重定向 URL")
    registration: Literal["closed", "approval", "open"] | None = Field(default=None, description="新用户注册方式")
    allowed_tenant_keys: list[str] | None = Field(default=None, max_length=200, description="允许的飞书组织 tenant_key；空表示不限")


@admin_router.get("/auth/feishu", response_model=APIResponse[dict], summary="获取飞书登录配置", description="返回生效配置；App Secret 只报告是否已设置")
def get_feishu_login_settings(user: User = Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[dict]:
    return success_response(load_feishu_settings_sync(db).admin_view())


@admin_router.put("/auth/feishu", response_model=APIResponse[dict], summary="修改飞书登录配置", description="部署配置管理的字段不可修改")
def update_feishu_login_settings(data: FeishuLoginSettingsUpdate, user: User = Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[dict]:
    changes = data.model_dump(exclude_unset=True, exclude={"clear_app_secret"})
    try:
        updated = save_admin_settings(db, changes, clear_app_secret=data.clear_app_secret)
        db.commit()
    except FeishuSettingsError as exc:
        db.rollback()
        return error_response(str(exc), 400)
    logging.info("admin_event=feishu_login_settings_updated admin=%s fields=%s", user.id, ",".join(sorted(changes)) or "-")
    return success_response(updated.admin_view(), "Feishu login settings updated")


class EnterpriseConnectionUpdate(BaseModel):
    """是否让该企业连接接管其组织的网页飞书登录。"""

    model_config = ConfigDict(extra="forbid")

    web_login_enabled: StrictBool = Field(description="开启后该组织的人经企业连接登录网页")


@admin_router.get(
    "/auth/feishu/enterprise-connections",
    response_model=APIResponse[list],
    summary="可用于网页登录的企业连接",
    description="列出飞书企业连接及能否接管网页登录；不返回 tenant_key 或 App ID",
)
def get_enterprise_connections(user: User = Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[list]:
    return success_response(list_enterprise_connections(db, load_feishu_settings_sync(db)))


@admin_router.put(
    "/auth/feishu/enterprise-connections/{account_id}",
    response_model=APIResponse[dict],
    summary="开关企业连接的网页登录",
    description="只有登录应用本身的企业连接可以开启；关闭后该组织回到基础层",
)
def update_enterprise_connection(
    account_id: Annotated[str, PathParam(min_length=1, max_length=32)],
    data: EnterpriseConnectionUpdate,
    user: User = Depends(admin_manager),
    db: Session = Depends(get_db),
) -> APIResponse[dict]:
    try:
        view = set_web_login(db, load_feishu_settings_sync(db), account_id, data.web_login_enabled)
        db.commit()
    except EnterpriseConnectionError as exc:
        db.rollback()
        # Like the registration review: the reason is the message the page translates.
        return error_response(exc.reason, 404 if exc.reason == "not_found" else 409)
    logging.info("admin_event=enterprise_web_login_updated admin=%s connection=%s enabled=%s", user.id, account_id, data.web_login_enabled)
    return success_response(view, "Enterprise connection updated")


@admin_router.get("/auth/registration-requests", response_model=APIResponse[dict], summary="注册申请列表", description="飞书新用户的注册申请，默认只列待审批")
def list_registration_requests(
    state: Literal["pending", "approved", "rejected"] | None = "pending",
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user: User = Depends(admin_manager),
    db: Session = Depends(get_db),
) -> APIResponse[dict]:
    return success_response(list_requests(db, state=state, page=page, page_size=page_size))


def _review(db: Session, action: str, request_id: str, admin_id: str) -> APIResponse[dict]:
    try:
        if action == "approve":
            result = approve_request(db, request_id, decided_by=admin_id)
        else:
            result = reject_request(db, request_id, decided_by=admin_id)
        db.commit()
    except RegistrationReviewError as exc:
        db.rollback()
        status = 404 if exc.reason == "not_found" else 409
        return error_response(exc.reason, status)
    except IntegrityError:
        db.rollback()
        return error_response("identity_in_use", 409)
    logging.info("admin_event=registration_request_%s admin=%s request=%s", action, admin_id, request_id)
    return success_response(result)


@admin_router.post("/auth/registration-requests/{request_id}/approve", response_model=APIResponse[dict], summary="批准注册申请", description="在一个事务里创建账号、个人空间和飞书登录身份")
def approve_registration_request(request_id: str, user: User = Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[dict]:
    return _review(db, "approve", request_id, user.id)


@admin_router.post("/auth/registration-requests/{request_id}/reject", response_model=APIResponse[dict], summary="拒绝注册申请", description="拒绝后此人仍可关联已有账号")
def reject_registration_request(request_id: str, user: User = Depends(admin_manager), db: Session = Depends(get_db)) -> APIResponse[dict]:
    return _review(db, "reject", request_id, user.id)


@admin_router.get("/ingestion/tasks")
async def list_ingestion_tasks(request: Request, response: Response, user: User = Depends(admin_manager), db: AsyncSession = Depends(get_async_db)) -> APIResponse:
    # The enterprise CLI can send a condition in the body of a GET. Never
    # silently widen a filtered request to all tenants.
    if request.query_params or (await request.body()).strip() not in (b"", b"{}"):
        response.status_code = 501
        return error_response("Filtered admin ingestion queries are not supported", code=501)
    _, tasks = await ingestion_task_service.list_ingestion_tasks(db, user, None)
    return success_response(data=tasks)


@admin_router.put("/ingestion/tasks")
async def stop_ingestion_tasks(
    request: ingestion_task_service.RemoveIngestionsRequest, response: Response, user: User = Depends(admin_manager), db: AsyncSession = Depends(get_async_db)
) -> APIResponse:
    try:
        stopped = await ingestion_task_service.stop_ingestion_tasks(db, user, request.tasks)
    except ingestion_task_service.TaskSelectionError as exc:
        response.status_code = int(exc.code)
        return error_response(str(exc), code=exc.code)
    return success_response(data=[{"task_id": job["id"], "status": job["status"]} for job in stopped])


@admin_router.delete("/ingestion/tasks")
async def remove_ingestion_tasks(
    request: ingestion_task_service.RemoveIngestionsRequest, response: Response, user: User = Depends(admin_manager), db: AsyncSession = Depends(get_async_db)
) -> APIResponse:
    try:
        return success_response(data=await ingestion_task_service.remove_ingestion_tasks(db, user, request.tasks))
    except ingestion_task_service.TaskSelectionError as exc:
        response.status_code = int(exc.code)
        return error_response(str(exc), code=exc.code)
